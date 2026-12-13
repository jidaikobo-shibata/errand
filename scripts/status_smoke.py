#!/usr/bin/env python3
"""Check compact status layout and bounded scrolling using fake transport."""
from pathlib import Path
import sys
from unittest.mock import Mock, patch
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from errand.ui import Application, GLib, Gtk
root = Path(__file__).resolve().parent.parent
app = Application(isolated=True, command=[sys.executable, str(root / 'tests/fake_server.py')])
failures = []
stage = 0


def verify_notifications():
    if not sys.platform.startswith('linux'):
        return
    window = app.window
    view = window.current
    other = window.new_tab()
    complete = dict(busy=False, message='入力を待っています。', status='completed')

    with patch.object(app, 'send_notification') as send, \
            patch.object(app, 'withdraw_notification') as withdraw:
        with patch.object(window, 'is_active', return_value=True):
            view.event('user', {'text': '表示中の依頼'})
            view.event('state', complete)
        send.assert_not_called()
        window.set_visible(False)
        view.event('user', {'text': '背面で実行した依頼'})
        view.event('state', complete)
        view.event('state', complete)
        send.assert_called_once()
        identifier, _notification = send.call_args.args
        assert window.current is other
        app.activate_action('show-completed-conversation', GLib.Variant('s', identifier))
        assert window.current is view and window.get_visible()
        withdraw.assert_called_once_with(identifier)

        window.set_visible(False)
        view.event('user', {'text': '中断した依頼'})
        view.event('state', {**complete, 'status': 'interrupted'})
        send.assert_called_once()
        app.save_preferences({'completion-notifications': False})
        view.event('user', {'text': '通知を無効にした依頼'})
        view.event('state', complete)
        send.assert_called_once()


def verify_dock_badge():
    window = app.window
    first = window.current
    other = window.new_tab()
    complete = dict(busy=False, message='入力を待っています。', status='completed')
    if sys.platform == 'darwin':
        assert app.mac_dock_badge is not None
    badge = Mock(wraps=app.mac_dock_badge)
    with patch.object(app, 'mac_dock_badge', badge), patch.object(window, 'is_active', return_value=True):
        app.save_preferences({'completion-notifications': True})
        window.set_visible(True)
        other.event('user', {'text': '表示中の会話'})
        other.event('state', complete)
        badge.set_count.assert_not_called()

        for _ in range(2):
            first.event('user', {'text': '別のタブの依頼'})
            first.event('state', complete)
            badge.set_count.assert_called_with(1)
        window.set_visible(False)
        other.event('user', {'text': '隠していたときの依頼'})
        other.event('state', complete)
        badge.set_count.assert_called_with(2)
        window.set_visible(True)
        window.clear_current_notification()
        badge.set_count.assert_called_with(1)
        window.tabs.set_selected_page(first.page)
        badge.set_count.assert_called_with(0)
        assert not window.unread_completions


def verify():
    global stage
    try:
        view = app.window.current
        if stage == 0:
            view.status.set_text('入力を待っています。')
            stage = 1
        elif stage in (1, 3):
            assert view.status_scroll.get_height() <= 36, view.status_scroll.get_height()
            assert view.navigation_buttons['first'].get_parent().get_height() <= 28
            assert view.status_scroll.get_policy()[1] == Gtk.PolicyType.NEVER
            if stage == 3:
                verify_notifications()
                verify_dock_badge()
                print('PASS: compact idle status and navigation, long-log scrolling, shrinking after completion')
                print('PASS: background completion notifications and unread Dock badge counts')
                app.quit()
                return False
            view.status.set_text('実行コマンド\n' * 100)
            stage = 2
        elif stage == 2:
            scroll = view.status_scroll
            assert scroll.get_height() <= 160, scroll.get_height()
            assert scroll.get_policy()[1] == Gtk.PolicyType.AUTOMATIC
            adjustment = scroll.get_vadjustment()
            assert adjustment.get_upper() > adjustment.get_page_size()
            adjustment.set_value(100)
            assert adjustment.get_value() == 100
            view.status.set_text('入力を待っています。')
            stage = 3
    except Exception as exc:
        failures.append(exc)
        app.quit()
        return False
    return True


app.connect('activate', lambda _: GLib.timeout_add(150, verify))
app.run([])
if failures:
    raise failures[0]
