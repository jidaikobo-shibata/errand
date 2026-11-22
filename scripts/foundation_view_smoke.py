#!/usr/bin/env python3
"""Exercise the shared view with a minimal host, without importing Errand."""
from pathlib import Path
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from chat_foundation.gtk.conversation import Conversation, Gdk, Gio, GLib, Gtk

app = Gtk.Application(application_id='jp.jidaikobo.FoundationTest',
                      flags=Gio.ApplicationFlags.NON_UNIQUE)
failures = []


def run(_):
    view = None
    window = Gtk.ApplicationWindow(application=app)
    session = Mock(busy=False, approvals_reviewer='user', approval_modes=(), startup_message=None)
    login = Mock()
    runtime = Mock(active=False)
    settings = Mock()
    settings.get.return_value = 'user'
    services = Mock()
    services.conversation.return_value = session
    services.login.return_value = login

    def menu(conversation):
        button = Gtk.MenuButton()
        button.menu = Gtk.Popover()
        button.set_popover(button.menu)
        return button

    host = SimpleNamespace(
        product=SimpleNamespace(startup_tips=('共通画面の案内',), setup_description='準備の案内'),
        services=services, command=None, runtime=runtime, smoke=True, settings=settings,
        create_bookmark_menu=menu)
    try:
        view = Conversation(window, host, None)
        window.current = view
        window.set_child(view)
        window.present()
        assert view.status.get_text() == '共通画面の案内'
        assert view.setup_description.get_text() == '準備の案内'
        session.load_models.assert_not_called()
        services.conversation.assert_called_once()
        view.input.get_buffer().set_text('依頼')
        buffer = view.input.get_buffer()
        buffer.select_range(buffer.get_start_iter(), buffer.get_end_iter())
        view.prompt_input.insert_pasted_prompt('長' * 1_820_000, view.prompt_input.revision)
        assert buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True) == '依頼'
        assert buffer.get_has_selection()
        assert 'ファイル' in view.status.get_text()
        view.prompt_input.insert_pasted_prompt('短いお願い', view.prompt_input.revision)
        assert buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True) == '短いお願い'
        old_revision = view.prompt_input.revision
        buffer.place_cursor(buffer.get_start_iter())
        view.prompt_input.insert_pasted_prompt('差し替え', old_revision)
        assert buffer.get_char_count() == len('短いお願い')
        for separator in ('\r', '\r\n', '\u2028', '\u2029'):
            assert not view.prompt_fits(separator * 2_000)
        buffer.insert_at_cursor('\n' * 2_000)
        assert buffer.get_line_count() == 1
        buffer.set_text('a' * 4_096)
        buffer.insert_at_cursor('b')
        assert buffer.get_char_count() == 4_096
        assert '4,096文字' in view.status.get_text()
        buffer.set_text('a' * 4_095)
        buffer.begin_user_action()
        buffer.insert_at_cursor('b')
        buffer.end_user_action()
        buffer.select_range(buffer.get_end_iter(), buffer.get_iter_at_offset(4_094))
        buffer.begin_user_action()
        buffer.delete_selection(True, True)
        buffer.end_user_action()
        buffer.begin_user_action()
        buffer.insert_at_cursor('日本語')
        buffer.end_user_action()
        buffer.place_cursor(buffer.get_start_iter())
        buffer.insert_at_cursor('X')
        assert buffer.get_char_count() == 4_096
        assert buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True) == 'a' * 4_095 + 'b'
        assert buffer.get_iter_at_mark(buffer.get_insert()).get_offset() == 0
        assert not buffer.get_can_redo()
        assert buffer.get_char_count() == 4_096
        buffer.undo()
        assert buffer.get_char_count() == 4_095
        assert view.input.activate_action('text.redo', None)
        assert buffer.get_char_count() == 4_096
        assert not buffer.get_can_redo()
        assert buffer.get_char_count() == 4_096
        buffer.redo()
        assert buffer.get_char_count() == 4_096
        buffer.select_range(buffer.get_end_iter(), buffer.get_iter_at_offset(4_095))
        buffer.delete_selection(True, True)
        buffer.insert_at_cursor('日')
        assert buffer.get_text(buffer.get_iter_at_offset(4_095), buffer.get_end_iter(), True) == '日'
        assert view.prompt_fits('a' + '\u2028' * 1_999)
        separated = 'a' * 4_096 + '\u2028b'
        buffer.set_text(separated)
        buffer.delete(buffer.get_iter_at_offset(4_096), buffer.get_iter_at_offset(4_097))
        assert buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True) == separated
        buffer.set_text('a' * 4_096 + '\nb')
        buffer.delete(buffer.get_iter_at_offset(4_096), buffer.get_iter_at_offset(4_097))
        assert buffer.get_line_count() == 2
        buffer.select_range(buffer.get_iter_at_offset(4_097), buffer.get_iter_at_offset(4_096))
        buffer.delete_selection(True, True)
        buffer.insert_at_cursor('\nZ')
        assert buffer.get_text(buffer.get_iter_at_offset(4_094), buffer.get_end_iter(), True) == 'aa\nZb'
        buffer.undo()
        assert buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True) == 'a' * 4_096 + '\nb'
        buffer.redo()
        assert buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True) == 'a' * 4_096 + '\nZb'
        buffer.insert_at_cursor('x' * 4_097)
        assert buffer.get_char_count() == 4_099
        buffer.set_text('abc')
        buffer.select_range(buffer.get_start_iter(), buffer.get_iter_at_offset(1))
        buffer.delete_selection(True, True)
        deadline = time.monotonic() + 3
        while buffer.get_char_count() != 2:
            if time.monotonic() > deadline:
                raise AssertionError('Standalone selection deletion did not apply')
            GLib.MainContext.default().iteration(False)
        assert buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True) == 'bc'
        buffer.set_text('a' * 4_096 + '\nb')
        buffer.select_range(buffer.get_iter_at_offset(4_096), buffer.get_iter_at_offset(4_097))
        cut_clipboard = view.input.get_clipboard()
        original_content = Gdk.ContentProvider.new_for_bytes(
            'text/plain;charset=utf-8', GLib.Bytes.new(b'previous clipboard'))
        assert cut_clipboard.set_content(original_content)
        view.status.set_text('検証中')
        view.input.emit('cut-clipboard')
        assert cut_clipboard.get_content() == original_content
        assert buffer.get_line_count() == 2
        assert tuple(it.get_offset() for it in buffer.get_selection_bounds()) == (4_096, 4_097)
        assert '4,096文字' in view.status.get_text()
        for delete in (
                lambda: view.input.emit('delete-from-cursor', Gtk.DeleteType.CHARS, 1),
                lambda: view.input.emit('backspace'),
                lambda: view.input.emit('cut-clipboard'),
                lambda: view.input.activate_action('selection.delete', None)):
            buffer.set_text('abc')
            buffer.insert_at_cursor('d')
            buffer.select_range(buffer.get_start_iter(), buffer.get_iter_at_offset(1))
            delete()
            assert buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True) == 'bcd'
            buffer.undo()
            assert buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True) == 'abcd'
            buffer.select_range(buffer.get_start_iter(), buffer.get_iter_at_offset(1))
            delete()
            buffer.place_cursor(buffer.get_end_iter())
            buffer.insert_at_cursor('X')
            assert buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True) == 'bcdX'
        # GTK's overwrite commit deletes one cursor position before inserting.
        view.input.set_overwrite(True)
        buffer.set_text('a' * 4_095 + 'b')
        for text in ('日本', '日'):
            buffer.place_cursor(buffer.get_iter_at_offset(4_095))
            buffer.begin_user_action()
            buffer.delete(buffer.get_iter_at_offset(4_095), buffer.get_end_iter())
            buffer.insert_at_cursor(text)
            buffer.end_user_action()
            expected = 'b' if len(text) > 1 else text
            assert buffer.get_text(buffer.get_iter_at_offset(4_095), buffer.get_end_iter(), True) == expected
        buffer.place_cursor(buffer.get_iter_at_offset(4_095))
        view.input.emit('delete-from-cursor', Gtk.DeleteType.CHARS, 1)
        assert buffer.get_char_count() == 4_095
        view.input.set_overwrite(False)
        buffer.set_text(('a' * 99 + '\n') * 1_000)
        buffer.insert_at_cursor('b')
        assert buffer.get_char_count() == 100_000
        buffer.set_text('依頼')
        # Exercise GTK's paste action and asynchronous clipboard read as well.
        buffer.set_text('')
        clipboard = view.input.get_clipboard()
        assert clipboard.set_content(Gdk.ContentProvider.new_for_bytes(
            'text/plain;charset=utf-8', GLib.Bytes.new(('貼り付け').encode('utf-8'))))
        view.input.emit('paste-clipboard')
        deadline = time.monotonic() + 3
        while buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True) != '貼り付け':
            if time.monotonic() > deadline:
                raise AssertionError(view.status.get_text())
            GLib.MainContext.default().iteration(False)
            time.sleep(.001)
        view.status.set_text('検証中')
        assert clipboard.set_content(Gdk.ContentProvider.new_for_bytes(
            'text/plain;charset=utf-8', GLib.Bytes.new(('😀' * 100_001).encode('utf-8'))))
        view.input.emit('paste-clipboard')
        deadline = time.monotonic() + 3
        while '10万文字' not in view.status.get_text():
            if time.monotonic() > deadline:
                raise AssertionError('Oversized clipboard paste was not rejected')
            GLib.MainContext.default().iteration(False)
            time.sleep(.001)
        assert buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True) == '貼り付け'
        # A clipboard provider that never answers must be cancelled.
        from chat_foundation.gtk import prompt_input
        stalled = Mock()
        with patch.object(prompt_input, 'PASTE_TIMEOUT_MS', 20):
            view.prompt_input.paste(stalled)
            request = view.prompt_input.pending
            deadline = time.monotonic() + 3
            while not request.is_cancelled():
                if time.monotonic() > deadline:
                    raise AssertionError('Stalled clipboard was not cancelled')
                GLib.MainContext.default().iteration(False)
                time.sleep(.001)
        assert '時間切れ' in view.status.get_text()
        assert view.prompt_input.pending is None
        view.prompt_input.paste(stalled)
        request = view.prompt_input.pending
        for mark in (buffer.get_insert(), buffer.get_selection_bound()):
            buffer.move_mark(mark, buffer.get_iter_at_mark(mark))
        assert not request.is_cancelled() and view.prompt_input.pending is request
        buffer.place_cursor(buffer.get_start_iter())
        assert request.is_cancelled() and view.prompt_input.pending is None
        # Exercise the middle-click handler with the primary clipboard.
        buffer.set_text('abc')
        view.input.get_settings().set_property('gtk-enable-primary-paste', True)
        primary = view.input.get_primary_clipboard()
        assert primary.set_content(Gdk.ContentProvider.new_for_bytes(
            'text/plain;charset=utf-8', GLib.Bytes.new(b'X')))
        rect = view.input.get_iter_location(buffer.get_start_iter())
        x, y = view.input.buffer_to_window_coords(Gtk.TextWindowType.WIDGET, rect.x, rect.y)
        gesture = Mock()
        view.prompt_input.paste_primary(gesture, 1, x, y)
        gesture.set_state.assert_called_once_with(Gtk.EventSequenceState.CLAIMED)
        deadline = time.monotonic() + 3
        while buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True) != 'Xabc':
            if time.monotonic() > deadline:
                raise AssertionError('Primary clipboard paste missed the click position')
            GLib.MainContext.default().iteration(False)
            time.sleep(.001)
        # Exercise the text drop handler with a bounded GIO stream.
        native_targets = [c for c in view.input.observe_controllers()
                          if isinstance(c, Gtk.DropTarget)]
        assert all(c.get_propagation_phase() == Gtk.PropagationPhase.NONE for c in native_targets)
        for payload, action, expected in (
                (b'Y', Gdk.DragAction.COPY, Gdk.DragAction.COPY),
                (b'Y', Gdk.DragAction.MOVE, Gdk.DragAction.MOVE),
                (b'Y' * 400_001, Gdk.DragAction.MOVE, Gdk.DragAction(0))):
            buffer.set_text('Xabc')
            drop = Mock()
            drop.get_actions.return_value = action
            drop.get_drag.return_value = None
            drop.get_formats.return_value = Gdk.ContentFormats.new(['text/plain'])
            stream = Gio.MemoryInputStream.new_from_bytes(GLib.Bytes.new(payload))
            drop.read_finish.return_value = (stream, 'text/plain')
            assert view.prompt_input.drop_text(None, drop, x, y)
            callback = drop.read_async.call_args.args[-1]
            callback(drop, None)
            deadline = time.monotonic() + 3
            while not drop.finish.called:
                if time.monotonic() > deadline:
                    raise AssertionError('Text drop did not finish')
                GLib.MainContext.default().iteration(False)
                time.sleep(.001)
            drop.finish.assert_called_once_with(expected)
            assert buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True) == (
                'YXabc' if expected else 'Xabc')
        buffer.set_text('abcd')
        buffer.select_range(buffer.get_iter_at_offset(1), buffer.get_iter_at_offset(3))
        drop.reset_mock()
        for offset in (1, 2, 3):
            with patch.object(view.prompt_input, 'offset_at', return_value=offset):
                assert not view.prompt_input.text_drop_motion(None, drop, x, y)
                assert not view.prompt_input.drop_text(None, drop, x, y)
        drop.read_async.assert_not_called()
        drop.finish.assert_not_called()
        assert buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True) == 'abcd'
        assert tuple(mark.get_offset() for mark in buffer.get_selection_bounds()) == (1, 3)
        with patch.object(view.prompt_input, 'offset_at', return_value=4):
            assert view.prompt_input.text_drop_motion(None, drop, x, y) == Gdk.DragAction.MOVE
        drop.get_formats.return_value = Gdk.ContentFormats.new(['text/plain', 'text/uri-list'])
        assert not view.prompt_input.accept_text_drop(None, drop)
        # A same-buffer move is measured after removing the source range.
        original = ('a' * 99 + '\n') * 999 + 'a' * 99 + 'b'
        buffer.set_text(original)
        buffer.select_range(buffer.get_iter_at_offset(99_999), buffer.get_end_iter())
        with patch.object(view.prompt_input, 'offset_at', return_value=99_999):
            view.prompt_input.capture_drag_selection(None, 1, x, y)
        for mark in (buffer.get_insert(), buffer.get_selection_bound()):
            buffer.move_mark(mark, buffer.get_iter_at_mark(mark))
        assert view.prompt_input.drag_selection_is_current()
        local = Mock()
        local.get_actions.return_value = Gdk.DragAction.MOVE
        local.get_drag.return_value.get_selected_action.return_value = Gdk.DragAction.MOVE
        local.get_drag.return_value.get_content.return_value = buffer.get_selection_content()
        local.get_formats.return_value = Gdk.ContentFormats.new_for_gtype(Gtk.TextBuffer)
        local.read_value_finish.return_value = buffer
        with patch.object(view.prompt_input, 'offset_at', return_value=0):
            assert view.prompt_input.drop_text(None, local, x, y)
        local.read_value_async.call_args.args[-1](local, None)
        local.read_async.assert_not_called()
        local.finish.assert_called_once_with(Gdk.DragAction(0))
        assert buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True) == 'b' + original[:-1]
        buffer.undo()
        assert buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True) == original
        # A different local field may be unable to delete its selected text.
        origin_view = Gtk.TextView()
        origin = origin_view.get_buffer()
        origin_input = prompt_input.PromptInput(origin_view, Mock(), Mock())
        origin.set_text('a' * 4_096 + '\nb')
        origin.select_range(origin.get_iter_at_offset(4_096), origin.get_iter_at_offset(4_097))
        with patch.object(origin_input, 'offset_at', return_value=4_096):
            origin_input.capture_drag_selection(None, 1, x, y)
        local.reset_mock()
        local.get_drag.return_value.get_content.return_value = origin.get_selection_content()
        local.read_value_finish.return_value = origin
        buffer.set_text('宛先')
        with patch.object(view.prompt_input, 'offset_at', return_value=0):
            assert view.prompt_input.drop_text(None, local, x, y)
        local.read_value_async.call_args.args[-1](local, None)
        local.read_async.assert_not_called()
        local.finish.assert_called_once_with(Gdk.DragAction(0))
        assert buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True) == '宛先'
        assert origin.get_line_count() == 2 and origin.get_has_selection()
        # Same text elsewhere is still a different drag source selection.
        origin.set_text('ab ab')
        origin.select_range(origin.get_start_iter(), origin.get_iter_at_offset(2))
        with patch.object(origin_input, 'offset_at', return_value=0):
            origin_input.capture_drag_selection(None, 1, x, y)
        origin.select_range(origin.get_iter_at_offset(3), origin.get_end_iter())
        local.reset_mock()
        with patch.object(view.prompt_input, 'offset_at', return_value=0):
            assert view.prompt_input.drop_text(None, local, x, y)
        local.read_value_async.call_args.args[-1](local, None)
        local.read_async.assert_not_called()
        local.finish.assert_called_once_with(Gdk.DragAction(0))
        assert '選択' in view.status.get_text()
        assert buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True) == '宛先'
        view.event('user', {'text': '依頼'})
        view.event('assistant', {'item_id': 'answer', 'text': '回答'})
        assert '依頼' in view.conversation_text()
        assert '回答' in view.conversation_text()
        view.selected_model = Mock(return_value={'model': 'test-model'})
        assert not view.send_button.get_focus_on_click()
        view.input.emit('preedit-changed', '変換中')
        view.send_button.emit('clicked')
        view.send(None)
        session.send.assert_not_called()
        assert '変換を確定' in view.status.get_text()
        view.input.emit('preedit-changed', '')
        buffer.set_text('依頼')
        source = Mock()
        stream = Gio.MemoryInputStream.new_from_bytes(GLib.Bytes.new('本文'.encode('utf-8')))
        source.read_finish.return_value = (stream, 'text/plain')
        view.prompt_input.read_text(source)
        view.send_button.emit('clicked')
        view.send(None)
        session.send.assert_not_called()
        assert '入力欄に反映' in view.status.get_text()
        source.read_async.call_args.args[-1](source, None)
        deadline = time.monotonic() + 3
        while view.prompt_input.pending is not None:
            if time.monotonic() > deadline:
                raise AssertionError('Pending paste did not complete')
            GLib.MainContext.default().iteration(False)
            time.sleep(.001)
        view.navigate_messages('first')
        assert not view._follow_bottom
        view.send(None)
        session.send.assert_called_once_with('依頼本文', model='test-model', effort=None)
        assert view._follow_bottom
        assert view._navigation_index is None
        assert view._highlight_widget is None
        view.user_scroll(None, 0, -1)
        assert not view._follow_bottom
        view.navigate_messages('first')
        session.send.side_effect = RuntimeError('送信失敗')
        view.send(None)
        assert not view._follow_bottom
        assert view._navigation_index == 0
        assert not any(name == 'errand' or name.startswith('errand.') for name in sys.modules)
        view.close()
        session.close.assert_called_once_with(wait=False)
        login.close.assert_called_once()
        runtime.unsubscribe.assert_called_once_with(view.setup_event)
        print('PASS: shared conversation, minimal host, messages and cleanup without Errand', flush=True)
    except Exception as error:
        failures.append(error)
    finally:
        if view is not None and not view.closed:
            view.close()
        window.destroy()
        GLib.idle_add(app.quit)


app.connect('activate', run)
app.run([sys.argv[0]])
if failures:
    raise failures[0]
