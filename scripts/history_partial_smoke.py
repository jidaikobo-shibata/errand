#!/usr/bin/env python3
"""Partial history UI with temporary fake files only; use an isolated display."""
from pathlib import Path
from concurrent.futures import Future
from unittest.mock import patch
import sys
import tempfile
import time
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import gi
gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
from gi.repository import Adw, Gio, GLib, Gtk
from chat_foundation.core.history import HistoryListing, HistoryStore, new_record
from chat_foundation.gtk.recent import RecentConversations

app = Adw.Application(application_id='jp.jidaikobo.PartialHistoryTest', flags=Gio.ApplicationFlags.NON_UNIQUE)
failures, opened = [], []
root = tempfile.TemporaryDirectory(prefix='errand-partial-history-')
store = HistoryStore(Path(root.name) / 'history')
records = [new_record('Codex') for _ in range(3)]
for index, record in enumerate(records):
    record.update(title=f'合成の相談{index}', updated=time.time() + index,
                  draft=f'合成の下書き{index}',
                  messages=[dict(heading='あなた', text=f'PRIVATE_FIXTURE_BODY_{index}', markdown=False)])
    store.save(record).result()
bad = store.path / (records[1]['id'] + '.json')
bad.write_bytes(b'{')
original = bad.stat()
state = dict(stage=0, deadline=time.monotonic() + 15)


def start(_):
    window = Adw.ApplicationWindow(application=app, default_width=560, default_height=500)
    window.present()
    state['window'] = window
    state['dialog'] = RecentConversations(store, opened.append, store.delete)
    state['dialog'].present(window)
    GLib.timeout_add(25, tick)


def tick():
    try:
        if time.monotonic() > state['deadline']:
            raise TimeoutError('partial history GUI check timed out')
        dialog = state['dialog']
        stage = state['stage']
        if stage in (0, 2):
            if not dialog.warning.get_visible():
                return True
            rows, child = [], dialog.list.get_first_child()
            while child is not None:
                rows.append(child)
                child = child.get_next_sibling()
            assert [row.get_title() for row in rows] == [records[2]['title'], records[0]['title']]
            message = dialog.warning.get_text()
            assert message == '読み込めなかった会話が1件あります。'
            assert 'PRIVATE_FIXTURE' not in message and root.name not in message and bad.name not in message
            assert dialog.warning.get_focusable() and dialog.warning.get_selectable()
            assert dialog.warning.grab_focus()
            rows[0 if stage == 0 else 1].emit('activated')
            state['stage'] += 1
        elif stage in (1, 3):
            if len(opened) < (1 if stage == 1 else 2):
                return True
            index = 2 if stage == 1 else 0
            assert opened[-1]['id'] == records[index]['id']
            assert opened[-1]['draft'] == records[index]['draft']
            assert opened[-1]['messages'][0]['text'] == f'PRIVATE_FIXTURE_BODY_{index}'
            assert bad.read_bytes() == b'{'
            assert (bad.stat().st_ino, bad.stat().st_mtime_ns, bad.stat().st_ctime_ns) == (
                original.st_ino, original.st_mtime_ns, original.st_ctime_ns)
            if stage == 1:
                state['dialog'] = RecentConversations(store, opened.append, store.delete)
                state['dialog'].present(state['window'])
                state['stage'] = 2
            else:
                dialog = RecentConversations(store, opened.append, store.delete)
                state['dialog'] = dialog
                dialog.present(state['window'])
                state['stage'] = 4
        elif stage == 4:
            if not dialog.warning.get_visible():
                return True
            # Repair affects only this synthetic fixture; warning must disappear.
            store.save(records[1]).result()
            dialog.reload()
            state['stage'] = 5
        elif stage == 5:
            if dialog.warning.get_visible():
                return True
            assert dialog.list.get_first_child().get_title() == records[2]['title']
            # Exercise the actual asynchronous reload error path.
            denied = Future()
            denied.set_exception(PermissionError('synthetic private path'))
            with patch.object(store, 'recent_metadata', return_value=denied):
                dialog.reload()
            state['stage'] = 6
        elif stage == 6:
            if '読み込めませんでした' not in dialog.status.get_text():
                return True
            assert dialog.list.get_first_child() is None
            assert not dialog.warning.get_visible()
            assert 'synthetic private path' not in dialog.status.get_text()
            dialog.loaded(HistoryListing(unreadable_count=3))
            assert dialog.warning.get_visible()
            assert dialog.status.get_text() == '表示できる会話はありません。'
            dialog.loaded([])
            assert not dialog.warning.get_visible()
            assert dialog.status.get_text() == '保存した会話はまだありません。'
            print('PASS: two healthy records and drafts open from real rows, focusable sanitized warning, unchanged bad file, repair and directory error')
            app.quit()
            return False
    except Exception as error:
        import traceback
        traceback.print_exc()
        failures.append(error)
        app.quit()
        return False
    return True


try:
    app.connect('activate', start)
    app.run([sys.argv[0]])
finally:
    store.close()
    root.cleanup()
assert state['stage'] == 6 or failures, 'GUI checks did not complete'
raise SystemExit(bool(failures))
