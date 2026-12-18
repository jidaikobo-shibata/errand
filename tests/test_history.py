"""Recovery, atomic persistence, retention, privacy and isolated host contracts."""
from copy import deepcopy
import json
import os
from pathlib import Path
import tempfile
import subprocess
import sys
import time
import threading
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
        rejected = self.store.recent().result()
        self.assertEqual(rejected, [])
        self.assertEqual(rejected.unreadable_count, 1)
        self.assertTrue(name.is_symlink())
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
        rejected = self.store.recent().result()
        self.assertEqual(rejected, [])
        self.assertEqual(rejected.unreadable_count, 1)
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

    def test_metadata_lists_do_not_reread_unchanged_bodies(self):
        records = [self.record() for _ in range(3)]
        for record in records:
            self.store.save(record).result()
        with patch.object(self.store, '_read_one', wraps=self.store._read_one) as read:
            metadata = self.store.recent_metadata().result()
            self.assertEqual(read.call_count, 3)
            self.assertNotIn('messages', metadata[0])
            read.reset_mock()
            self.store.recent_metadata().result()
            read.assert_not_called()
            self.assertEqual(self.store.load(records[0]['id']).result()['id'], records[0]['id'])
            self.assertEqual(read.call_count, 1)
        name = self.path / (records[1]['id'] + '.json')
        changed = json.loads(name.read_text())
        changed['title'] = '外部で変わった名前'
        name.write_text(json.dumps(changed))
        metadata = self.store.recent_metadata().result()
        self.assertIn('外部で変わった名前', [r['title'] for r in metadata])
        name.write_text('{')
        rejected = self.store.recent_metadata().result()
        self.assertEqual(len(rejected), 2)
        self.assertEqual(rejected.unreadable_count, 1)
        self.assertEqual({r['id'] for r in rejected}, {records[0]['id'], records[2]['id']})
        for row in rejected:
            self.assertEqual(self.store.load(row['id']).result()['messages'], validate_record(records[0])['messages'])
        self.assertEqual(name.read_text(), '{')

    def test_pending_saves_keep_only_latest_body_and_all_waiters_complete(self):
        gate, entered = threading.Event(), threading.Event()
        self.store._pool.submit(lambda: (entered.set(), gate.wait(5)))
        entered.wait(1)
        value = self.record()
        futures = []
        try:
            with patch.object(self.store, '_save', wraps=self.store._save) as save:
                for index in range(40):
                    value['draft'] = str(index)
                    futures.append(self.store.save(value))
                self.assertEqual(len(self.store._writes), 1)
                self.assertEqual(self.store._writes[value['id']][0]['draft'], '39')
                gate.set()
                for future in futures:
                    future.result(timeout=3)
                self.assertEqual(save.call_count, 1)
            self.assertEqual(self.store.load(value['id']).result()['draft'], '39')
        finally:
            gate.set()

    def test_coalescing_respects_delete_and_read_ordering_boundaries(self):
        gate = threading.Event()
        self.store._pool.submit(lambda: gate.wait(5))
        value = self.record(draft='削除の前')
        try:
            before = self.store.save(value)
            delete = self.store.delete(value['id'])
            absent = self.store.load(value['id'])
            value['draft'] = '削除の後の新しい保存'
            after = self.store.save(value)
            gate.set()
            before.result(timeout=3)
            delete.result(timeout=3)
            with self.assertRaises(FileNotFoundError):
                absent.result(timeout=3)
            after.result(timeout=3)
            self.assertEqual(self.store.load(value['id']).result()['draft'], '削除の後の新しい保存')
        finally:
            gate.set()

    def test_coalesced_write_failure_reaches_every_waiter_and_can_retry(self):
        gate = threading.Event()
        self.store._pool.submit(lambda: gate.wait(5))
        try:
            with patch.object(self.store, '_save', side_effect=OSError('disk full')):
                futures = [self.store.save(self.record(id='a' * 32)) for _ in range(4)]
                gate.set()
                for future in futures:
                    with self.assertRaises(OSError):
                        future.result(timeout=3)
            self.store.save(self.record(id='a' * 32)).result()
            self.assertEqual(len(self.store.recent_metadata().result()), 1)
        finally:
            gate.set()

    def test_deactivate_batch_uses_cached_metadata_and_protects_reactivated_record(self):
        records = [self.record(pinned=True) for _ in range(4)]
        for record in records:
            self.store.save(record).result()
        self.store.recent_metadata().result()
        gate = threading.Event()
        self.store._pool.submit(lambda: gate.wait(5))
        try:
            with patch.object(self.store, '_read_one', wraps=self.store._read_one) as read:
                futures = [self.store.deactivate(record['id']) for record in records]
                self.assertTrue(all(f is futures[0] for f in futures))
                gate.set()
                futures[0].result(timeout=3)
                read.assert_not_called()
        finally:
            gate.set()

    def test_reopened_record_stays_active_after_old_view_cleanup(self):
        value = self.record(updated=time.time() - 31 * 86400)
        self.store.activate(value['id'])
        self.store.save(value).result()
        gate = threading.Event()
        self.store._pool.submit(lambda: gate.wait(5))
        try:
            released = self.store.deactivate(value['id'])
            self.store.activate(value['id'])
            gate.set()
            released.result(timeout=3)
            self.assertEqual(len(self.store.recent_metadata().result()), 1)
            self.store.deactivate(value['id']).result()
            self.assertEqual(self.store.recent_metadata().result(), [])
        finally:
            gate.set()

    def test_cleanup_batch_cannot_expire_another_tabs_pending_final_save(self):
        old = time.time() - 31 * 86400
        first, second = self.record(updated=old), self.record(updated=old)
        for value in (first, second):
            self.store.activate(value['id'])
            self.store.save(value).result()
        self.store.recent_metadata().result()
        gate = threading.Event()
        self.store._pool.submit(lambda: gate.wait(5))
        original = self.store._save
        def save(value):
            # Earlier cleanup must still protect this tab's prior durable data.
            self.assertTrue((self.path / (second['id'] + '.json')).exists())
            original(value)
        try:
            with patch.object(self.store, '_save', side_effect=save):
                released_first = self.store.deactivate(first['id'])
                second['updated'] = time.time()
                saved = self.store.save(second)
                released_second = self.store.deactivate(second['id'])
                gate.set()
                for future in (released_first, saved, released_second):
                    future.result(timeout=3)
            self.assertEqual([r['id'] for r in self.store.recent_metadata().result()], [second['id']])
        finally:
            gate.set()

    def test_partial_listing_preserves_expired_and_over_count_records_until_repair(self):
        records = [self.record(updated=time.time() - 31 * 86400)]
        records += [self.record(updated=time.time() + i) for i in range(22)]
        for value in records:
            self.store.save(value).result()
        bad = self.path / (records[-1]['id'] + '.json')
        bad.write_bytes(b'{')
        before = {p.name: p.read_bytes() for p in self.path.glob('*.json')}
        info = bad.stat()
        for operation in (self.store.recent_metadata, self.store.recent):
            listing = operation().result()
            self.assertEqual(len(listing), 22)
            self.assertEqual(listing.unreadable_count, 1)
            self.assertIn(records[0]['id'], [r['id'] for r in listing])
        self.store.deactivate(records[0]['id']).result()
        self.assertEqual({p.name: p.read_bytes() for p in self.path.glob('*.json')}, before)
        self.assertEqual((bad.stat().st_ino, bad.stat().st_mtime_ns, bad.stat().st_ctime_ns),
                         (info.st_ino, info.st_mtime_ns, info.st_ctime_ns))
        bad.write_text(json.dumps(records[-1]))
        complete = self.store.recent_metadata().result()
        self.assertEqual(complete.unreadable_count, 0)
        self.assertEqual(len(complete), 20)
        self.assertNotIn(records[0]['id'], [r['id'] for r in complete])

    def test_rejected_file_is_retried_without_rereading_healthy_cached_bodies(self):
        records = [self.record(updated=time.time() + i) for i in range(3)]
        for value in records:
            self.store.save(value).result()
        first = self.store.recent_metadata().result()
        self.assertEqual([r['id'] for r in first], [r['id'] for r in reversed(records)])
        bad = self.path / (records[1]['id'] + '.json')
        bad.write_bytes(b'\xff')
        for _ in range(2):
            with patch.object(self.store, '_read_one', wraps=self.store._read_one) as read:
                result = self.store.recent_metadata().result()
                self.assertEqual([r['id'] for r in result], [records[2]['id'], records[0]['id']])
                self.assertEqual(result.unreadable_count, 1)
                read.assert_called_once_with(records[1]['id'])
        bad.write_text(json.dumps(records[1]))
        result = self.store.recent_metadata().result()
        self.assertEqual(result.unreadable_count, 0)
        self.assertEqual([r['id'] for r in result], [r['id'] for r in reversed(records)])
        with patch.object(self.store, '_read_one', wraps=self.store._read_one) as read:
            self.store.recent_metadata().result()
            read.assert_not_called()

    def test_individual_validation_failures_do_not_weaken_checks_or_block_other_records(self):
        healthy, rejected = self.record(), self.record()
        self.store.save(healthy).result()
        self.store.save(rejected).result()
        bad = self.path / (rejected['id'] + '.json')
        for data in (b'{', b'\xff', json.dumps({**rejected, 'version': 2}).encode(),
                     json.dumps({**rejected, 'id': 'a' * 32}).encode()):
            bad.write_bytes(data)
            result = self.store.recent_metadata().result()
            self.assertEqual([r['id'] for r in result], [healthy['id']])
            self.assertEqual(result.unreadable_count, 1)
            with self.assertRaises((ValueError, UnicodeError)):
                self.store.load(rejected['id']).result()
            self.assertEqual(bad.read_bytes(), data)
        bad.write_text(json.dumps(rejected))
        bad.chmod(0o644)
        result = self.store.recent_metadata().result()
        self.assertEqual(result.unreadable_count, 1)
        with self.assertRaises(OSError):
            self.store.load(rejected['id']).result()
        self.assertEqual(bad.stat().st_mode & 0o777, 0o644)

    def test_full_snapshot_read_failure_also_blocks_retention_after_cached_metadata(self):
        old = self.record(updated=time.time() - 31 * 86400, pinned=True)
        broken, healthy = self.record(), self.record()
        for record in (old, broken, healthy):
            self.store.save(record).result()
        self.store.recent_metadata().result()
        old['pinned'] = False
        self.store.save(old).result()
        original = self.store._read_one
        def read(identifier):
            if identifier == broken['id']:
                raise PermissionError('synthetic denied file')
            return original(identifier)
        with patch.object(self.store, '_read_one', side_effect=read):
            result = self.store.recent().result()
            self.store.deactivate(broken['id']).result()
            self.assertTrue((self.path / (old['id'] + '.json')).exists())
            with self.assertRaises(PermissionError):
                self.store.load(broken['id']).result()
            self.assertEqual(self.store.recent_metadata().result().unreadable_count, 1)
        self.assertEqual(result.unreadable_count, 1)
        self.assertEqual({r['id'] for r in result}, {old['id'], healthy['id']})
        self.assertTrue((self.path / (old['id'] + '.json')).exists())

    def test_directory_enumeration_failure_is_not_an_empty_or_partial_listing(self):
        self.store.save(self.record()).result()
        self.store.recent_metadata().result()
        with patch('chat_foundation.core.history.os.listdir', side_effect=PermissionError('private path')):
            with self.assertRaises(PermissionError):
                self.store.recent_metadata().result()

    def test_unknown_version_and_nonfinite_time_not_silently_accepted(self):
        for changes in ({'version': 2}, {'version': True}, {'id': 1}, {'updated': 1e12}, {'updated': float('nan')}, {'updated': float('inf')}, {'messages': [1]}):
            with self.assertRaises(ValueError):
                validate_record({**self.record(), **changes})


if __name__ == '__main__':
    unittest.main()
