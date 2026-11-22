#!/usr/bin/env python3
"""Offline bookmark UI checks; use a private Wayland display."""
from pathlib import Path
from unittest.mock import Mock, patch
import sys
import time
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from errand.ui import Application, Gdk, Gio, GLib, Gtk

app = Application(smoke=True, isolated=True)
errors = []

def check():
    try:
        view = app.window.current
        menu = view.bookmark_button
        view.prompt_input.read_text(Mock())
        request = view.prompt_input.pending
        menu.choose({'text': '定番の依頼'})
        assert view.prompt_input.pending is request and not request.is_cancelled()
        assert app.window.tabs.get_n_pages() == 1 and not menu.prompt()
        assert '入力欄に反映' in view.status.get_text()
        view.prompt_input.cancel()
        view.input.emit('preedit-changed', '変換中')
        menu.choose({'text': '定番の依頼'})
        assert app.window.tabs.get_n_pages() == 1 and not menu.prompt()
        assert '変換を確定' in view.status.get_text()
        view.input.emit('preedit-changed', '')
        app.window.set_focus(view.input)
        assert app.window.get_focus() is view.input
        for action_name, owner, callback in (
                ('preferences', app, 'open_preferences'),
                ('quit', app.window, 'quit_application')):
            action = Gio.SimpleAction.new(action_name, None)
            action.connect('activate', app.run_application_menu_action)
            with patch.object(owner, callback) as handler:
                view.input.emit('preedit-changed', '変換中')
                action.activate(None)
                handler.assert_not_called()
                view.input.emit('preedit-changed', '')
                action.activate(None)
                handler.assert_called_once_with()
        input_buffer = view.input.get_buffer()
        input_buffer.set_text('abc')
        input_buffer.place_cursor(input_buffer.get_iter_at_offset(1))
        control = Gdk.ModifierType.CONTROL_MASK
        view.input.emit('preedit-changed', '変換中')
        for keyval in (Gdk.KEY_Up, Gdk.KEY_Down, Gdk.KEY_Home, Gdk.KEY_End):
            assert not app.window.key_controller.emit('key-pressed', keyval, 0, control)
            assert input_buffer.get_iter_at_mark(input_buffer.get_insert()).get_offset() == 1
        view.input.emit('preedit-changed', '')
        for keyval, offset in ((Gdk.KEY_Up, 0), (Gdk.KEY_Down, 3),
                               (Gdk.KEY_Home, 0), (Gdk.KEY_End, 3)):
            assert app.window.key_controller.emit('key-pressed', keyval, 0, control)
            assert input_buffer.get_iter_at_mark(input_buffer.get_insert()).get_offset() == offset
        original_bindings = app.action_bindings

        def custom_bindings(action):
            return ('<Control>n',) if action == 'new-tab' else original_bindings(action)

        with patch.object(app, 'action_bindings', side_effect=custom_bindings):
            with patch.object(app.window, 'run_shortcut') as shortcut:
                view.input.emit('preedit-changed', '変換中')
                assert not app.window.key_controller.emit('key-pressed', Gdk.KEY_n, 0, control)
                shortcut.assert_not_called()
                view.input.emit('preedit-changed', '')
                assert app.window.key_controller.emit('key-pressed', Gdk.KEY_n, 0, control)
                shortcut.assert_called_once_with('new-tab')
        input_buffer.set_text('')
        view.input.emit('preedit-changed', '変換中')
        assert not app.window.key_controller.emit('key-pressed', Gdk.KEY_Escape, 0, Gdk.ModifierType(0))
        assert app.window.get_visible()
        view.input.emit('preedit-changed', '')
        assert app.window.key_controller.emit('key-pressed', Gdk.KEY_Escape, 0, Gdk.ModifierType(0))
        assert not app.window.get_visible()
        app.window.present()
        menu.popup()
        save_current = menu.save_current_button
        assert menu.menu.get_visible() and not save_current.get_sensitive()
        assert view.prompt_input.insert_pasted_prompt('翻訳してください。', view.prompt_input.revision)
        assert menu.menu.get_visible() and save_current.get_sensitive()
        view.input.get_buffer().set_text(' ')
        assert menu.menu.get_visible() and not save_current.get_sensitive()
        menu.menu.popdown()
        app.open_preferences()
        prefs = app.preferences
        deadline = time.monotonic() + 3
        while prefs._key_busy:
            if time.monotonic() > deadline:
                raise AssertionError('Isolated key status check did not finish')
            GLib.MainContext.default().iteration(False)
            time.sleep(.001)
        assert not prefs.key_save.get_focus_on_click()
        fake_store = Mock()
        prefs.credential_store = fake_store
        prefs.key_entry.set_text('test-prefix')
        key_text = prefs.key_entry.get_delegate()
        with patch('errand.preferences.threading.Thread') as worker:
            key_text.emit('preedit-changed', '変換中')
            prefs.key_save.emit('clicked')
            worker.assert_not_called()
            fake_store.save.assert_not_called()
            assert '入力を確定' in prefs.key_status.get_subtitle()
            key_text.emit('preedit-changed', '')
            prefs.key_entry.set_text('test-prefix-completed')
            with patch('errand.preferences.KEY_WRITE_WAIT_MS', 100):
                prefs.key_save.emit('clicked')
            with patch.object(app, 'quit') as quit_app, patch.object(app, 'save_preferences') as save_settings:
                prefs.close()
                prefs.save_button.emit('clicked')
                app.window.quit_application()
                assert prefs.get_visible() and app.preferences is prefs and not prefs._key_closed
                quit_app.assert_not_called()
                save_settings.assert_not_called()
            deadline = time.monotonic() + 3
            while not prefs._key_write_delayed:
                if time.monotonic() > deadline:
                    raise AssertionError('Key write delay did not surface')
                GLib.MainContext.default().iteration(False)
                time.sleep(.001)
            assert '応答を待っています' in prefs.key_status.get_subtitle()
            with patch.object(app, 'quit') as quit_app:
                prefs.close()
                wait_dialog = prefs._key_wait_dialog
                assert wait_dialog is not None
                wait_dialog.emit('response', 'wait')
                wait_dialog.force_close()
                quit_app.assert_not_called()
                app.window.quit_application()
                assert prefs._key_wait_dialog is not None
                quit_dialog = prefs._key_wait_dialog
                quit_dialog.emit('response', 'quit')
                quit_dialog.force_close()
                quit_app.assert_called_once_with()
                app.window.quit_application()
                assert prefs._key_wait_dialog is not None
            worker.call_args.kwargs['target']()
            fake_store.save.assert_called_once_with('test-prefix-completed')
        deadline = time.monotonic() + 3
        while prefs._key_busy:
            if time.monotonic() > deadline:
                raise AssertionError('Key write result did not arrive')
            GLib.MainContext.default().iteration(False)
            time.sleep(.001)
        assert '保存済み' in prefs.key_status.get_subtitle()
        assert prefs._key_wait_dialog is None
        with patch.object(app, 'quit') as quit_app:
            app.window.quit_application()
            quit_app.assert_called_once_with()
        assert prefs.get_application() is app
        assert not prefs.save_button.get_focus_on_click()
        path_entry = prefs.path.get_delegate()
        prefs.set_focus(path_entry)
        with patch.object(app, 'get_active_window', return_value=prefs):
            action = Gio.SimpleAction.new('quit', None)
            action.connect('activate', app.run_application_menu_action)
            with patch.object(app.window, 'quit_application') as quit_application, \
                    patch.object(app, 'save_preferences') as save_preferences:
                path_entry.emit('preedit-changed', '変換中')
                prefs.save_button.emit('clicked')
                action.activate(None)
                save_preferences.assert_not_called()
                quit_application.assert_not_called()
                assert prefs.get_visible() and 'パスの変換を確定' in prefs.message.get_text()
                path_entry.emit('preedit-changed', '')
                prefs.path.set_text('/bin/sh')
                action.activate(None)
                quit_application.assert_called_once_with()
                prefs.save_button.emit('clicked')
                assert save_preferences.call_args.args[0]['codex-path'] == '/bin/sh'
        assert app.preferences is None
        view.input.get_buffer().set_text('翻訳してください。')
        menu.refresh()
        save_current = next(child for child in menu.menu.get_child()
                            if isinstance(child, Gtk.Button) and child.get_label() == '今の入力を保存…')
        with patch.object(menu, 'edit') as edit:
            view.input.emit('preedit-changed', '変換中')
            save_current.emit('clicked')
            edit.assert_not_called()
            assert '変換を確定' in view.status.get_text()
            view.input.emit('preedit-changed', '')
            view.prompt_input.read_text(Mock())
            save_current.emit('clicked')
            edit.assert_not_called()
            assert '入力欄に反映' in view.status.get_text()
            assert view.prompt_input.pending is not None
            view.prompt_input.cancel()
            view.input.get_buffer().set_text('翻訳してください。本文')
            save_current.emit('clicked')
            edit.assert_called_once_with(text='翻訳してください。本文')
        view.input.get_buffer().set_text('')
        key = app.bookmarks.save('納品前チェック', '報告書を確認してください。')
        oversized = '長' * 4_097
        try:
            app.bookmarks.save('長いお願い', oversized)
        except ValueError:
            pass
        else:
            raise AssertionError('Oversized bookmark was saved')
        view.input.get_buffer().set_text('下書き')
        menu.choose({'text': oversized})
        assert app.window.tabs.get_n_pages() == 1
        assert menu.prompt() == '下書き'
        view.input.get_buffer().set_text('')
        menu.refresh()
        menu.popup()
        assert menu.menu.get_visible()
        assert app.window.key_controller.emit('key-pressed', 65307, 0, 0)
        assert not menu.menu.get_visible()
        menu.choose(app.bookmarks.items[0])
        assert app.window.tabs.get_n_pages() == 1
        assert menu.prompt() == '報告書を確認してください。'
        assert view.session.thread_id is None and not view.session.busy
        menu.choose(app.bookmarks.items[0])
        assert app.window.tabs.get_n_pages() == 2
        assert menu.prompt() == '報告書を確認してください。'
        target = app.window.current
        target.input.get_buffer().set_text('')
        target.attachments['/fixture'] = object()
        target.bookmark_button.choose(app.bookmarks.items[0])
        assert app.window.tabs.get_n_pages() == 2
        assert app.window.current is target
        assert target.bookmark_button.prompt() == '報告書を確認してください。'
        assert '/fixture' in target.attachments
        # A draft with an attachment still opens a separate tab, preserving both.
        target.bookmark_button.choose(app.bookmarks.items[0])
        assert app.window.tabs.get_n_pages() == 3
        assert '/fixture' in target.attachments
        assert target.bookmark_button.prompt() == '報告書を確認してください。'
        target.attachments.clear()
        busy_view = app.window.current
        busy_view.input.get_buffer().set_text('')
        busy_view.session._busy = True
        try:
            busy_view.bookmark_button.choose(app.bookmarks.items[0])
            assert app.window.tabs.get_n_pages() == 4
            assert app.window.current is not busy_view
            assert busy_view.bookmark_button.prompt() == ''
        finally:
            busy_view.session._busy = False
        new = app.window.current.bookmark_button
        dialog, name, editor, save, error = new.edit(text='翻訳してください。')
        assert dialog.get_application() is app
        with patch.object(app, 'get_active_window', return_value=dialog):
            for field in (name, editor):
                dialog.set_focus(field)
                for action_name, owner, callback in (
                        ('preferences', app, 'open_preferences'),
                        ('quit', app.window, 'quit_application')):
                    action = Gio.SimpleAction.new(action_name, None)
                    action.connect('activate', app.run_application_menu_action)
                    with patch.object(owner, callback) as handler:
                        field.emit('preedit-changed', '変換中')
                        action.activate(None)
                        handler.assert_not_called()
                        field.emit('preedit-changed', '')
                        action.activate(None)
                        handler.assert_called_once_with()
        editor_buffer = editor.get_buffer()
        original = editor_buffer.get_char_count()
        editor_buffer.insert_at_cursor('行\n' * 2_000)
        assert editor_buffer.get_char_count() == original
        assert '2,000行' in error.get_text()
        assert dialog.has_css_class('errand-window')
        save.emit('clicked')
        assert error.get_text() and len(app.bookmarks.items) == 1
        name.get_buffer().set_text('翻訳')
        name_buffer = name.get_buffer()
        name_buffer.select_range(name_buffer.get_start_iter(), name_buffer.get_end_iter())
        name_input = name_buffer._prompt_input()
        assert not name_input.insert_pasted_prompt('確認\u2028作業', name_input.revision)
        assert not name_input.insert_pasted_prompt('あ' * 101, name_input.revision)
        assert name_buffer.get_has_selection()
        assert name_buffer.get_text(name_buffer.get_start_iter(), name_buffer.get_end_iter(), True) == '翻訳'
        assert '100文字' in error.get_text()
        assert name_input.insert_pasted_prompt('あ' * 100, name_input.revision)
        assert name_buffer.get_char_count() == 100
        name_buffer.set_text('翻訳')
        save.emit('clicked')
        assert len(app.bookmarks.items) == 2
        assert app.bookmarks.items[-1]['text'] == '翻訳してください。'
        dialog, name, editor, save, error = new.edit(app.bookmarks.items[0])
        name.get_buffer().set_text('納品前の確認')
        assert not save.get_focus_on_click()
        name.emit('preedit-changed', '変換中')
        save.emit('clicked')
        assert dialog.get_visible() and '変換を確定' in error.get_text()
        assert app.bookmarks.items[0]['name'] == '納品前チェック'
        name.emit('preedit-changed', '')
        editor.emit('preedit-changed', '変換中')
        save.emit('clicked')
        assert dialog.get_visible() and '変換を確定' in error.get_text()
        assert app.bookmarks.items[0]['name'] != '納品前の確認'
        editor.emit('preedit-changed', '')
        prompt_input = editor.get_buffer()._prompt_input()
        prompt_input.read_text(Mock())
        save.emit('clicked')
        assert dialog.get_visible() and '入力欄に反映' in error.get_text()
        assert app.bookmarks.items[0]['name'] != '納品前の確認'
        prompt_input.cancel()
        save.emit('clicked')
        assert app.bookmarks.items[0]['id'] == key
        assert app.bookmarks.items[0]['name'] == '納品前の確認'
        manager = new.manage()
        assert manager.has_css_class('errand-window')
        assert manager.get_visible()
        def find_delete(widget):
            if isinstance(widget, Gtk.Button) and widget.get_label() == '削除':
                return widget
            child = widget.get_first_child()
            while child:
                found = find_delete(child)
                if found:
                    return found
                child = child.get_next_sibling()
        delete = find_delete(manager)
        assert delete is not None
        delete.emit('clicked')
        alert = manager.get_visible_dialog()
        assert alert is not None
        alert.emit('response', 'cancel')
        alert.close()
        assert len(app.bookmarks.items) == 2
        delete.emit('clicked')
        manager.get_visible_dialog().emit('response', 'delete')
        assert len(app.bookmarks.items) == 1
        assert app.bookmarks.items[0]['name'] == '翻訳'
        manager.close()
        assert all(not c.session.busy and c.session.thread_id is None for c in app.window.conversations)
        print('PASS: bookmark menu, no submission, draft/attachment preservation, validation, edit and management')
    except Exception as exc:
        import traceback
        traceback.print_exc()
        errors.append(exc)
    finally:
        app.quit()
    return False

app.connect('activate', lambda _: GLib.idle_add(check))
app.run([])
raise SystemExit(bool(errors))
