#!/usr/bin/env python3
"""Offline GUI recovery test; run on a separate Wayland display and D-Bus session."""
import sys
from pathlib import Path
from concurrent.futures import Future
from unittest.mock import Mock
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from errand.ui import Application, GLib
from chat_foundation.gtk.recent import RecentConversations
from chat_foundation.core.history import new_record

app = Application(isolated=True, smoke=True)
errors = []
ran = []


def check():
    ran.append(True)
    try:
        window = app.window
        view = window.current
        view.event('user', {'text': '続けたい相談', 'started_at': 1})
        view.event('delta', {'item_id': 'one', 'text': '途中の回答', 'received_at': 2})
        view.event('assistant', {'item_id': 'one', 'text': '完成した回答'})
        view.event('state', {'busy': False, 'message': '完了', 'status': 'completed', 'finished_at': 3})
        view.input.get_buffer().set_text('次の相談の書きかけ')
        view.history_schedule(immediate=True)
        record = app.history_store.recent().result()[0]
        identifier = record['id']
        assert record['messages'][1]['text'] == '完成した回答'
        assert record['messages'][1]['timing'] == '2.0秒 · 初字 1.0秒'
        assert record['draft'] == '次の相談の書きかけ'
        window.tabs.close_page(view.page)
        assert view.closed
        window.open_record(record)
        restored = window.current
        assert restored.archived
        assert restored.record['id'] == identifier
        assert '完成した回答' in restored.conversation_text()
        assert not restored.input.get_sensitive() and not restored.send_button.get_sensitive()
        assert restored.session._server is None
        assert restored.messages == {}  # prior wire IDs are not reused
        assert not restored.attachments and not restored.requests
        assert restored._history_timer is None  # opening does not refresh retention
        count = window.tabs.get_n_pages()
        window.open_record(record)
        assert window.current is restored and window.tabs.get_n_pages() == count
        restored.session.load_models = Mock()
        restored.history_continue(None)
        restored.session.load_models.assert_called_once()
        assert not restored.archived and restored.input.get_sensitive()
        restored.event('models', {'models': [{'model': 'test', 'displayName': 'test', 'supportedReasoningEfforts': []}],
                                  'default_model': 'test'})
        restored.session.send = Mock()
        restored.send(None)
        wire = restored.session.send.call_args.args[0]
        assert '完成した回答' in wire and '次の相談の書きかけ' in wire
        restored.event('user', {'text': wire})
        restored.event('submitted', {'text': wire})
        assert restored.record['messages'][-1]['text'] == '次の相談の書きかけ'
        assert restored._handoff is None
        assert restored.input.get_buffer().get_char_count() == 0
        restored.input.get_buffer().set_text('保存しない下書き')
        window.delete_record(identifier).result()
        restored.history_schedule(immediate=True)
        assert identifier not in [r['id'] for r in app.history_store.recent().result()]
        recent = RecentConversations(app.history_store, window.open_record, window.delete_record)
        recent.present(window)
        recent.loaded([record])
        assert recent.list.get_first_child().get_title() == '続けたい相談'
        recent.close()
        gemini = new_record('Gemini')
        gemini.update(title='Geminiの相談', model='previous-model', state='running',
                      messages=[dict(heading='あなた', text='過去の依頼', markdown=False),
                                dict(heading='Gemini', text='回答途中', markdown=True)])
        gemini_view = window.new_tab(restored=gemini)
        assert gemini_view.assistant_name == 'Gemini'
        assert gemini_view.session._server is None and not gemini_view.session.busy
        assert gemini_view.archived and not gemini_view.requests
        assert '途中まで' in gemini_view.status.get_text()
        untouched = app.history_store.recent().result()
        app.settings.values['save-conversations'] = False
        private = window.new_tab()
        private.input.get_buffer().set_text('全体で保存をオフ')
        private.history_schedule(immediate=True)
        private.close()
        assert app.history_store.recent().result() == untouched
        app.settings.values['save-conversations'] = True
        long_view = window.new_tab(restored=gemini)
        long_view.history_continue = Mock()  # Never start a real model lookup in this test.
        long_view._handoff = '長' * 100_001
        try:
            long_view.history_wrap_submission('続けて')
            raise AssertionError('long context was silently truncated')
        except ValueError:
            pass
        long_view.summary_text = '過去の会話の要約'
        assert '過去の会話の要約' in long_view.history_wrap_submission('続けて')
        empty = window.new_tab()
        empty.input.get_buffer().set_text('消す下書き')
        empty.history_checkpoint().result()
        empty_id = empty.record['id']
        assert empty_id in [r['id'] for r in app.history_store.recent().result()]
        previous_update = empty.record['updated']
        empty.history_checkpoint().result()
        assert empty.record['updated'] == previous_update
        empty.input.get_buffer().set_text('')
        empty.history_checkpoint().result()
        assert empty_id not in [r['id'] for r in app.history_store.recent().result()]
        failed_write = Future()
        failed_write.set_exception(OSError('disk full'))
        gemini_view.history_checkpoint = Mock(return_value=failed_write)
        success, failure = Mock(), Mock()
        window.after_history([gemini_view], success, failure)
        success.assert_not_called()
        failure.assert_called_once()
        assert gemini_view.history_warning.get_visible()
        good_write = Future()
        good_write.set_result(None)
        gemini_view.history_checkpoint = Mock(return_value=good_write)
        window.after_history([gemini_view], success, Mock())
        success.assert_called_once()
        restored.history_failed()
        assert restored.history_warning.get_visible()
        print('PASS: local recovery, draft/timing, lazy view, explicit handoff, deduplication, deletion and save failure')
    except Exception as exc:
        import traceback
        traceback.print_exc()
        errors.append(exc)
    finally:
        app.quit()
    return False

app.connect('activate', lambda _: GLib.idle_add(check))
app.run([sys.argv[0]])
assert ran, 'Recovery checks never ran'
raise SystemExit(bool(errors))
