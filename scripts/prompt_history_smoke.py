#!/usr/bin/env python3
"""Check per-tab prompt recall, acceptance and draft preservation."""
from pathlib import Path
from unittest.mock import Mock
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from errand.ui import Application, Gdk, GLib, Gtk
from smoke_support import foreground_on_activate, input_ready, wait_for

root = Path(__file__).resolve().parent.parent
app = Application(isolated=True, command=[sys.executable, str(root / 'tests/fake_server.py')])
failures = []
logic_only = "--logic-only" in sys.argv
foreground_on_activate(app)


def verify(_):
    try:
        view = app.window.current
        buffer = view.input.get_buffer()
        keys = app.window.key_controller
        def press(key):
            if logic_only:
                return view.recall_prompt(-1 if key == Gdk.KEY_Up else 1)
            return keys.emit('key-pressed', key, 0, Gdk.ModifierType(0))
        def text():
            return buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), False)
        view.input.grab_focus()
        if not logic_only:
            assert view.input.has_focus()
        assert not press(Gdk.KEY_Up)
        for draft in ('最初のお願い\n二行目', '次のお願い'):
            buffer.set_text(draft)
            sent = draft + '\n対象ファイル（検証用）'
            view.pending_submission = (draft, {}, sent, view._draft_revision)
            view.event('submitted', {'text': sent})
        assert view.prompt_history == ['最初のお願い\n二行目', '次のお願い']
        view.prompt_input.read_text(Mock())
        request = view.prompt_input.pending
        assert not press(Gdk.KEY_Up)
        assert view.prompt_input.pending is request and not request.is_cancelled()
        view.prompt_input.cancel()
        view.input.emit('preedit-changed', '変換中')
        assert not press(Gdk.KEY_Up)
        assert not press(Gdk.KEY_Down)
        assert not text()
        view.input.emit('preedit-changed', '')
        assert not text()
        assert press(Gdk.KEY_Up) and text() == '次のお願い'
        assert press(Gdk.KEY_Up) and text() == '最初のお願い\n二行目'
        assert press(Gdk.KEY_Up) and text() == '最初のお願い\n二行目'
        assert press(Gdk.KEY_Down) and text() == '次のお願い'
        assert press(Gdk.KEY_Down) and text() == ''
        assert not press(Gdk.KEY_Down)
        # Cursor-navigation keys accept the recalled prompt, even at an edge.
        for key in (Gdk.KEY_Left, Gdk.KEY_Right, Gdk.KEY_Home, Gdk.KEY_End):
            buffer.set_text('')
            assert press(Gdk.KEY_Up) and press(Gdk.KEY_Up)
            original = text()
            assert view._prompt_history_index == 0
            assert not view.prompt_keys.emit('key-pressed', key, 0, Gdk.ModifierType(0))
            assert not press(Gdk.KEY_Up)
            assert not press(Gdk.KEY_Down)
            assert text() == original
            # Once accepted, GTK's normal Up movement can reach the first line.
            view.input.emit('move-cursor', Gtk.MovementStep.DISPLAY_LINES, -1, False)
            assert buffer.get_iter_at_mark(buffer.get_insert()).get_line() == 0
        # A click accepts the prompt without swallowing selection gestures.
        buffer.set_text('')
        assert press(Gdk.KEY_Up)
        view.prompt_pointer.emit('pressed', 1, 10., 10.)
        assert not press(Gdk.KEY_Up) and text() == '次のお願い'
        # Cursor/selection changes made by GTK or accessibility also accept it.
        buffer.set_text('')
        assert press(Gdk.KEY_Up)
        buffer.place_cursor(buffer.get_start_iter())
        assert not press(Gdk.KEY_Up)
        buffer.set_text('')
        assert press(Gdk.KEY_Up)
        buffer.select_range(buffer.get_start_iter(), buffer.get_end_iter())
        assert not press(Gdk.KEY_Up)
        buffer.set_text('')
        assert press(Gdk.KEY_Up)
        buffer.insert_at_cursor('を編集', -1)
        assert not press(Gdk.KEY_Up)
        assert text() == '次のお願いを編集'
        buffer.set_text('書きかけ')
        assert not press(Gdk.KEY_Up)
        # An accepted older submission must not overwrite a newer draft.
        view.pending_submission = ('送ったお願い', {}, '送ったお願い', view._draft_revision - 1)
        view.event('submitted', {'text': '送ったお願い'})
        assert text() == '書きかけ'
        buffer.set_text('')
        assert press(Gdk.KEY_Up) and text() == '送ったお願い'
        # Failed/unacknowledged submissions are not history entries.
        view.pending_submission = ('失敗したお願い', {}, '失敗したお願い', view._draft_revision)
        view.event('error', {'message': '検証エラー'})
        view.event('state', {'busy': False, 'status': 'failed', 'message': '失敗'})
        assert '失敗したお願い' not in view.prompt_history
        assert view.pending_submission is None
        buffer.set_text('受理待ちのお願い')
        view.pending_submission = ('受理待ちのお願い', {}, '受理待ちのお願い', view._draft_revision)
        view.event('error', {'message': '処理中の警告'})
        view.event('submitted', {'text': '受理待ちのお願い'})
        assert view.prompt_history[-1] == '受理待ちのお願い'
        assert not text()
        buffer.set_text('同じお願い')
        view.pending_submission = ('同じお願い', {}, '同じお願い', view._draft_revision)
        buffer.set_text('')
        buffer.set_text('同じお願い')
        view.event('submitted', {'text': '同じお願い'})
        assert text() == '同じお願い'
        view.pending_submission = ('同じお願い', {}, '同じお願い', view._draft_revision)
        view.input.emit('preedit-changed', '変換中')
        view.event('submitted', {'text': '同じお願い'})
        assert text() == '同じお願い'
        view.input.emit('preedit-changed', '')
        other = app.window.new_tab()
        assert not other.prompt_history
        assert view.prompt_history
        view.event('reset', {})
        assert not view.prompt_history
        print('PASS: accepted prompt history, multiline recall, empty return, editing, draft preservation and tab isolation'
              + (' (logic only; physical focus not checked)' if logic_only else ''))
    except Exception as exc:
        failures.append(exc)
    finally:
        app.quit()


app.connect('activate', lambda _: wait_for(app, lambda: (app.window.current.input.get_mapped()
                                                       if logic_only else input_ready(app)),
                                         lambda: verify(app), failures, 'prompt history editor focus'))
app.run([])
if failures:
    raise failures[0]
