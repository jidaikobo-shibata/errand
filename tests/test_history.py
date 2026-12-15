"""Recovery, atomic persistence, retention, privacy and isolated host contracts."""
from copy import deepcopy
import json
import os
from pathlib import Path
import tempfile
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from chat_foundation.core.history import HistoryStore, new_record, validate_record


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.path = Path(self.root.name) / 'conversations'
        self.store = HistoryStore(self.path)

    def tearDown(self):
        self.store.close()
        self.root.cleanup()

    def record(self, **kwargs):
        value = new_record('Gemini')
        value.update(messages=[dict(heading='あなた', text='依頼', markdown=False)], **kwargs)
        return value

    def test_atomic_private_roundtrip_and_copied_submission(self):
        value = self.record(draft='書きかけ', state='running', attachments=['/tmp/not-read'])
        value['messages'].append(dict(heading='Gemini', text='途中まで', markdown=True,
                                      timing='1.0秒', timing_detail='詳細'))
        result = self.store.save(value)
        value['draft'] = '変更後'
        result.result()
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o700)
        self.assertEqual(next(self.path.glob('*.json')).stat().st_mode & 0o777, 0o600)
        self.store.close()
        self.store = HistoryStore(self.path)
        saved = self.store.recent().result()[0]
        self.assertEqual(saved['draft'], '書きかけ')
        self.assertEqual(saved['messages'][1]['text'], '途中まで')
        self.assertEqual(saved['state'], 'running')
        self.assertEqual(saved['attachments'], ['/tmp/not-read'])

    def test_replace_failure_preserves_last_good_snapshot(self):
        value = self.record(draft='前の内容')
        self.store.save(value).result()
        value['draft'] = '新しい内容'
        with patch('chat_foundation.core.history.os.replace', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                self.store.save(value).result()
        self.assertEqual(self.store.recent().result()[0]['draft'], '前の内容')
        self.assertEqual(len(list(self.path.iterdir())), 1)

    def test_retention_pins_and_active_records_are_protected(self):
        old = time.time() - 31 * 86400
        pin, active, expired = (self.record(updated=old, pinned=True), self.record(updated=old), self.record(updated=old))
        self.store.activate(active['id'])
        for value in (pin, active, expired):
            self.store.save(value).result()
        for index in range(23):
            self.store.save(self.record(updated=time.time() + index)).result()
        saved = self.store.recent().result()
        self.assertEqual(len(saved), 22)
        self.assertIn(pin['id'], [v['id'] for v in saved])
        self.assertIn(active['id'], [v['id'] for v in saved])
        self.assertNotIn(expired['id'], [v['id'] for v in saved])
        self.store.deactivate(active['id'])
        self.assertNotIn(active['id'], [v['id'] for v in self.store.recent().result()])

    def test_ordered_delete_cannot_be_overtaken_by_previous_saves(self):
        value = self.record()
        for index in range(20):
            value['draft'] = str(index)
            self.store.save(value)
        self.store.delete(value['id']).result()
        self.assertEqual(self.store.recent().result(), [])

    def test_snapshot_whitelist_excludes_transport_and_auth_fields(self):
        value = self.record()
        value.update(api_key='secret', requests=[1], approval_mode='yolo', transport={'secret': 1})
        value['messages'][0]['raw_rpc'] = {'secret': 2}
        self.store.save(value).result()
        encoded = next(self.path.glob('*.json')).read_text()
        self.assertNotIn('secret', encoded)
        self.assertNotIn('approval', encoded)
        with self.assertRaises(ValueError):
            validate_record({**value, 'id': '../elsewhere'})

    def test_directory_and_record_symlinks_are_never_followed(self):
        target = Path(self.root.name) / 'target'
        target.mkdir(mode=0o700)
        self.path.symlink_to(target, target_is_directory=True)
        with self.assertRaises(OSError):
            self.store.save(self.record()).result()
        self.path.unlink()
        self.path.mkdir(mode=0o700)
        outside = Path(self.root.name) / 'outside'
        outside.write_text('keep')
        value = self.record()
        name = self.path / (value['id'] + '.json')
        name.symlink_to(outside)
        with self.assertRaises(OSError):
            self.store.recent().result()
        self.store.save(value).result()
        self.assertEqual(outside.read_text(), 'keep')
        self.assertFalse(name.is_symlink())

    def test_unsafe_permissions_and_corrupt_records_fail_visibly(self):
        self.path.mkdir(mode=0o755)
        with self.assertRaises(OSError):
            self.store.recent().result()
        self.path.chmod(0o700)
        value = self.record()
        self.store.save(value).result()
        name = self.path / (value['id'] + '.json')
        name.write_text('{')
        with self.assertRaises(ValueError):
            self.store.recent().result()
        self.assertEqual(name.read_text(), '{')

    def test_isolated_store_never_touches_disk_and_flushes_on_close(self):
        isolated = HistoryStore()
        value = self.record()
        isolated.save(value)
        isolated.close()
        self.assertEqual(isolated._memory[value['id']]['messages'][0]['text'], '依頼')
        self.assertFalse(self.path.exists())

    def test_abrupt_exit_leaves_received_snapshot_readable(self):
        script = """
import os, sys
from chat_foundation.core.history import HistoryStore, new_record
store = HistoryStore(sys.argv[1])
record = new_record('Codex')
record.update(draft='未送信の相談', state='running', messages=[
    dict(heading='Codex', text='ここまで受信', markdown=True)])
store.save(record).result()
os._exit(17)
"""
        result = subprocess.run([sys.executable, '-c', script, str(self.path)], capture_output=True)
        self.assertEqual(result.returncode, 17, result.stderr.decode())
        saved = self.store.recent().result()[0]
        self.assertEqual(saved['draft'], '未送信の相談')
        self.assertEqual(saved['messages'][0]['text'], 'ここまで受信')
        self.assertEqual(saved['state'], 'running')

    def test_crash_during_replace_cleans_orphan_without_exposing_partial_record(self):
        script = """
import os, sys
from chat_foundation.core.history import HistoryStore, new_record
store = HistoryStore(sys.argv[1])
record = new_record()
record['draft'] = '書き込み途中の本文'
os.replace = lambda *a, **k: os._exit(18)
store.save(record).result()
"""
        result = subprocess.run([sys.executable, '-c', script, str(self.path)], capture_output=True)
        self.assertEqual(result.returncode, 18, result.stderr.decode())
        self.assertTrue(list(self.path.glob('.*.tmp')))
        self.assertEqual(self.store.recent().result(), [])
        self.assertFalse(list(self.path.glob('.*.tmp')))

    def test_second_writer_cannot_clean_active_temporary_files(self):
        self.store.save(self.record()).result()
        temporary = self.path / ('.' + 'a' * 32 + '.tmp')
        temporary.write_text('in progress')
        other = HistoryStore(self.path)
        try:
            with self.assertRaises(OSError):
                other.recent().result()
            self.assertTrue(temporary.exists())
        finally:
            other.close()

    def test_unknown_version_and_nonfinite_time_not_silently_accepted(self):
        for changes in ({'version': 2}, {'version': True}, {'id': 1}, {'updated': 1e12}, {'updated': float('nan')}, {'updated': float('inf')}, {'messages': [1]}):
            with self.assertRaises(ValueError):
                validate_record({**self.record(), **changes})


if __name__ == '__main__':
    unittest.main()
