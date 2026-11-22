from concurrent.futures import Future
from io import BytesIO
import json
import os
import signal
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import threading
import unittest
from unittest.mock import Mock, patch

from chat_foundation.acp.session import Session
from chat_foundation.core.process_rpc import JsonRpcProcess, RpcError


class TransportTests(unittest.TestCase):
    def test_malformed_error_response_releases_all_pending_requests(self):
        disconnected = Mock()
        transport = JsonRpcProcess([], '.', Mock(), Mock(), disconnected)
        with patch.object(transport, '_write'):
            first = transport.request('first')
            second = transport.request('second')
        transport._process = Mock(stdout=BytesIO(b'{"id": 1, "error": null}\n'))
        transport._read_stdout()

        for future in (first, second):
            with self.assertRaisesRegex(RpcError, '不正な形式'):
                future.result(timeout=0)
        disconnected.assert_called_once()

    def test_transport_skips_forced_signal_after_the_group_exits(self):
        transport = JsonRpcProcess([], '.', Mock(), Mock(), Mock())
        transport._process = Mock()
        for exist, expected in ((False, [signal.SIGTERM]), (True, [signal.SIGTERM, 0])):
            with self.subTest(exist=exist):
                transport._stopped = False
                with patch.object(transport, '_signal_group', side_effect=[exist, False]) as send_signal:
                    transport.close()
                    self.assertEqual([call.args[0] for call in send_signal.call_args_list], expected)

    def test_request_after_reader_ends_fails_without_writing(self):
        transport = JsonRpcProcess([], '.', Mock(), Mock(), Mock())
        transport._process = Mock(stdout=BytesIO(), poll=Mock(return_value=None))
        transport._read_stdout()

        with self.assertRaisesRegex(RpcError, '接続が切れました'):
            transport.request('too-late').result(timeout=0)
        transport._process.stdin.write.assert_not_called()

    def test_write_failure_keeps_existing_disconnect_error(self):
        transport = JsonRpcProcess([], '.', Mock(), Mock(), Mock())

        def disconnect_during_write(_):
            transport._fail_pending(RpcError('disconnected'))
            raise OSError('write failed')

        with patch.object(transport, '_write', side_effect=disconnect_during_write):
            future = transport.request('first')
        with self.assertRaisesRegex(RpcError, 'disconnected'):
            future.result(timeout=0)


class ACPTests(unittest.TestCase):
    def make_session(self, dispatch=None, arguments=()):
        events, launches = [], []

        def launch(directory, instructions, summary=False):
            launches.append((directory, instructions, summary))
            return {'command': [sys.executable, str(Path(__file__).with_name('fake_acp_server.py')), *arguments],
                    'cwd': directory, 'excluded_models': ['auto'],
                    'environment': {'PATH': os.environ.get('PATH', '/usr/bin:/bin')}}

        session = Session(lambda kind, data: events.append((kind, data)), launch=launch,
                          dispatch=dispatch or (lambda fn: fn()), instructions='work',
                          summary_instructions='summary-only', assistant_name='Offline', required_mode='default')
        self.addCleanup(session.close)
        session.load_models()
        self.until(lambda: not session._loading_models)
        return session, events, launches

    def until(self, predicate):
        deadline = time.monotonic() + 5
        while not predicate():
            if time.monotonic() > deadline:
                self.fail('ACP operation timed out')
            time.sleep(.005)

    @unittest.skipUnless(sys.platform == 'linux', 'Linux /proc process-liveness check')
    def test_blocked_prompt_write_does_not_prevent_close_or_interrupt(self):
        for close in (True, False):
            with self.subTest(close=close):
                entered, release, finished = (threading.Event() for _ in range(3))
                server = Mock()
                server.close.side_effect = release.set

                def request(_method, _params):
                    entered.set()
                    if not release.wait(3):
                        raise AssertionError('Transport was not closed')
                    future = Future()
                    future.set_exception(RuntimeError('transport closed'))
                    return future

                server.request.side_effect = request
                events = []
                session = Session(lambda kind, data: events.append((kind, data)),
                                  dispatch=lambda fn: fn(), launch=Mock(), instructions='work',
                                  summary_instructions='summary')
                session._server = server
                session._session_id = 'test-session'
                session._busy = True
                try:
                    with patch.object(session, '_connect', return_value=server):
                        worker = session._pool.submit(session._send, session._generation, 'test', None, [])
                        self.assertTrue(entered.wait(1))

                        def stop():
                            if close:
                                session.close(wait=False)
                            else:
                                session.interrupt()
                            finished.set()

                        stopping = threading.Thread(target=stop)
                        stopping.start()
                        try:
                            self.assertTrue(finished.wait(1))
                            self.assertTrue(release.wait(1))
                            worker.result(timeout=1)
                        finally:
                            release.set()
                            stopping.join(timeout=2)
                    self.assertFalse(any(kind == 'submitted' for kind, _ in events))
                finally:
                    release.set()
                    session.close()

    def test_blocked_control_writes_do_not_prevent_close(self):
        for operation in ('cancel', 'answer'):
            with self.subTest(operation=operation):
                entered, release = threading.Event(), threading.Event()
                server = Mock()
                server.close.side_effect = release.set

                def blocked(*_):
                    entered.set()
                    release.wait(3)

                server.notify.side_effect = server.respond.side_effect = blocked
                session = Session(Mock(), dispatch=lambda fn: fn(), launch=Mock(),
                                  instructions='work', summary_instructions='summary')
                session._server = server
                session._session_id = 'test-session'
                session._item_id = 'test-turn'
                session._busy = True
                future = session._prompt_future = Future()
                try:
                    if operation == 'answer':
                        session._requests[1] = [{'optionId': 'yes'}]
                        self.assertTrue(session.answer(1, {'option_id': 'yes'}))
                    else:
                        session.interrupt()
                    self.assertTrue(entered.wait(1))
                    if operation == 'cancel':
                        future.set_result({})
                        session._finish(session._generation, 'end_turn')
                        self.assertTrue(session.busy, 'next turn must wait for the cancel write')
                    closer = threading.Thread(target=session.close, kwargs={'wait': False})
                    closer.start()
                    try:
                        closer.join(timeout=1)
                        self.assertFalse(closer.is_alive())
                        self.assertTrue(release.wait(1))
                    finally:
                        release.set()
                        closer.join(timeout=2)
                finally:
                    if not future.done():
                        future.set_result({})
                    release.set()
                    session.close()

    def test_interrupt_breaks_blocked_permission_reply_with_busy_pool(self):
        replying, notifying, release = (threading.Event() for _ in range(3))
        stop_finished = threading.Event()
        prompt = Future()
        server = Mock()
        server.request.return_value = prompt

        def block(started):
            started.set()
            release.wait(3)

        server.respond.side_effect = lambda *_: block(replying)
        server.notify.side_effect = lambda *_: block(notifying)

        def stop():
            if not prompt.done():
                prompt.set_exception(RuntimeError('transport closed'))
            release.set()
            stop_finished.wait(3)

        server.close.side_effect = stop
        events = []
        session = Session(lambda kind, data: events.append((kind, data)),
                          dispatch=lambda fn: fn(), launch=Mock(), instructions='work',
                          summary_instructions='summary')
        session._server = server
        session._session_id = 'test-session'
        session._item_id = 'test-turn'
        session._busy = True
        session._requests[1] = [{'optionId': 'yes'}]
        try:
            with patch.object(session, '_connect', return_value=server), \
                    patch('chat_foundation.acp.session.INTERRUPT_TIMEOUT_SECONDS', 0.1):
                receiving = session._pool.submit(session._send, session._generation, 'test', None, [])
                self.until(lambda: session._prompt_future is prompt)
                self.assertTrue(session.answer(1, {'option_id': 'yes'}))
                self.assertTrue(replying.wait(1))
                session.interrupt()
                self.assertTrue(notifying.wait(1))
                self.assertTrue(release.wait(1))
                receiving.result(timeout=1)
                self.until(lambda: session._cancel_notice_turn is None)
                self.assertTrue(session.busy, 'next turn must wait for the CLI to stop')
                with self.assertRaisesRegex(RuntimeError, '実行中'):
                    session.send('次の依頼')
                stop_finished.set()
                self.until(lambda: not session.busy)
                self.until(lambda: any(kind == 'state' and data.get('status') == 'interrupted'
                                       for kind, data in events))
                server.close.assert_called_once_with()
        finally:
            stop_finished.set()
            stop()
            session.close()

    def test_failed_permission_reply_keeps_turn_busy_until_transport_stops(self):
        stopping, release = threading.Event(), threading.Event()
        prompt = Future()
        server = Mock()
        server.request.return_value = prompt
        server.respond.side_effect = OSError('permission reply failed')

        def stop():
            prompt.set_exception(RuntimeError('transport closed'))
            stopping.set()
            release.wait(3)

        server.close.side_effect = stop
        events = []
        session = Session(lambda kind, data: events.append((kind, data)),
                          launch=Mock(), instructions='work', summary_instructions='summary')
        session._server = server
        session._session_id = 'test-session'
        session._item_id = 'test-turn'
        session._busy = True
        session._requests[1] = [{'optionId': 'yes'}]
        try:
            with patch.object(session, '_connect', return_value=server):
                receiving = session._pool.submit(session._send, session._generation, 'test', None, [])
                self.until(lambda: session._prompt_future is prompt)
                self.assertTrue(session.answer(1, {'option_id': 'yes'}))
                self.assertTrue(stopping.wait(1))
                receiving.result(timeout=1)
                self.assertTrue(session.busy)
                with self.assertRaisesRegex(RuntimeError, '実行中'):
                    session.send('次の依頼')
                release.set()
                self.until(lambda: any(kind == 'state' and data.get('status') == 'failed'
                                       for kind, data in events))
                self.assertFalse(session.busy)
                server.close.assert_called_once_with()
        finally:
            release.set()
            if not prompt.done():
                prompt.cancel()
            session.close()

    def test_failed_transport_stop_finishes_turn_and_prevents_reconnect(self):
        session, events, launches = self.make_session()
        server = session._server
        prompt = Future()
        prompt.set_exception(OSError('prompt failed'))
        original_request = server.request
        process = server._process
        scratch = Path(session._scratch)
        with patch.object(server, 'request', side_effect=lambda method, params:
                          prompt if method == 'session/prompt' else original_request(method, params)), \
                patch.object(server, '_signal_group', side_effect=PermissionError('signal failed')):
            session.send('test')
            self.until(lambda: any(kind == 'state' and data.get('status') == 'failed'
                                   for kind, data in events))
            self.assertFalse(session.busy)
            self.assertTrue(any(kind == 'error' and '停止を確認できません' in data['message']
                                for kind, data in events))
            with self.assertRaisesRegex(RuntimeError, '停止を確認できません'):
                session.send('次の依頼')
            self.assertEqual(len(launches), 1)
            self.assertIsNone(process.poll())
            self.assertTrue(scratch.exists())

        session.close()
        self.assertIsNotNone(process.poll())
        self.assertFalse(scratch.exists())

    def test_close_keeps_working_directory_if_transport_stop_retry_fails(self):
        session, _, _ = self.make_session()
        server = session._server
        scratch = Path(session._scratch)
        with tempfile.TemporaryDirectory() as cleanup:
            self.addCleanup(server.close)
            try:
                with patch.object(server, '_signal_group', side_effect=PermissionError('signal failed')) as signal:
                    session._dispose_connection()
                    with self.assertLogs('chat_foundation.acp.session', level='ERROR'):
                        session.close()
                    self.assertEqual(signal.call_count, 2)
                    self.assertIsNone(server._process.poll())
                    self.assertTrue(scratch.is_dir())
            finally:
                server.close()
                if scratch.exists():
                    scratch.rename(Path(cleanup) / 'scratch')

    def test_reset_notification_is_queued_before_the_next_send(self):
        session, events, _ = self.make_session()
        cleaning, release, sending, sent = (threading.Event() for _ in range(4))
        cleanup = session._background_cleanup

        def pause_cleanup(callback):
            cleaning.set()
            release.wait(3)
            return cleanup(callback)

        def send():
            sending.set()
            session.send('next')
            sent.set()

        resetter = threading.Thread(target=session.reset)
        sender = threading.Thread(target=send)
        with patch.object(session, '_background_cleanup', side_effect=pause_cleanup), \
                patch.object(session._pool, 'submit'):
            resetter.start()
            try:
                self.assertTrue(cleaning.wait(1))
                sender.start()
                self.assertTrue(sending.wait(1))
                self.assertFalse(sent.wait(0.1))
            finally:
                release.set()
                resetter.join(timeout=4)
                if sender.ident is not None:
                    sender.join(timeout=4)
        self.assertTrue(sent.is_set())
        self.assertEqual([kind for kind, _ in events if kind in ('reset', 'user')], ['reset', 'user'])

    def test_close_during_initial_notification_does_not_submit_to_closed_pool(self):
        for operation, signal in (('send', 'user'), ('load_models', 'models_state')):
            with self.subTest(operation=operation):
                session, _, _ = self.make_session()

                def close_on_event(kind, _):
                    if kind == signal:
                        session.close()

                with patch.object(session, 'emit', side_effect=close_on_event):
                    if operation == 'send':
                        session.send('next')
                    else:
                        session.load_models()
                self.assertTrue(session._closed)

    def test_send_after_reset_waits_for_previous_transport_stop(self):
        session, events, launches = self.make_session()
        stopping, release, waiting = (threading.Event() for _ in range(3))
        server = session._server
        stop = server.close

        def delayed_stop():
            stopping.set()
            try:
                release.wait(5)
            finally:
                stop()

        with patch.object(server, 'close', side_effect=delayed_stop):
            try:
                session.reset()
                self.assertTrue(stopping.wait(1))
                stop_event = session._connection_stop
                self.assertIsNotNone(stop_event)
                wait = stop_event.wait

                def observed_wait():
                    waiting.set()
                    return wait()

                with patch.object(stop_event, 'wait', side_effect=observed_wait):
                    session.send('test')
                    self.assertTrue(waiting.wait(1))
                    self.assertEqual(len(launches), 1)
                    self.assertTrue(session.busy)
                    release.set()
                    self.until(lambda: any(kind == 'state' and data.get('status') == 'completed'
                                           for kind, data in events))
                self.assertEqual(len(launches), 2)
            finally:
                release.set()

    def test_async_close_completes_before_interpreter_exits(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pid_file = root / 'child.pid'
            agent = root / 'agent.py'
            agent.write_text(
                "import subprocess,sys\n"
                "child=subprocess.Popen([sys.executable,'-c',"
                "'import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);print(1,flush=True);time.sleep(60)'],stdout=subprocess.PIPE)\n"
                "child.stdout.readline()\n"
                "from pathlib import Path\n"
                "Path(sys.argv[1]).write_text(str(child.pid))\n" +
                Path(__file__).with_name('fake_acp_server.py').read_text())
            runner = root / 'runner.py'
            runner.write_text(
                'import sys,os,time\n'
                f'sys.path.insert(0,{str(Path(__file__).resolve().parents[1])!r})\n'
                'from chat_foundation.acp.session import Session\n'
                's=Session(lambda *_:None,instructions="",summary_instructions="",'
                f'launch=lambda d,i:dict(command=[sys.executable,{str(agent)!r},{str(pid_file)!r}],'
                'cwd=d,environment={"PATH":os.environ["PATH"]}))\n'
                's.load_models()\n'
                'while s._loading_models: time.sleep(.005)\n'
                'assert s._models\n'
                's.close(wait=False)\n')
            try:
                result = subprocess.run([sys.executable, str(runner)], capture_output=True, timeout=8)
                self.assertEqual(result.returncode, 0, result.stderr.decode())
                stat = Path('/proc') / pid_file.read_text() / 'stat'
                self.assertTrue(not stat.exists() or stat.read_text().split(') ', 1)[1].startswith('Z'))
            finally:
                if pid_file.exists():
                    try:
                        os.kill(int(pid_file.read_text()), signal.SIGKILL)
                    except ProcessLookupError:
                        pass

    def test_delayed_interrupt_cannot_cancel_the_next_turn(self):
        session, events, _ = self.make_session()
        entered, release, done = threading.Event(), threading.Event(), threading.Event()
        original = session._interrupt
        def delayed(generation, turn_id):
            entered.set()
            release.wait(4)
            original(generation, turn_id)
            done.set()
        session._interrupt = delayed
        self.addCleanup(release.set)
        session.send('SHORT')
        self.until(lambda: session._prompt_future is not None)
        session.interrupt()
        self.until(entered.is_set)
        self.until(lambda: not session.busy)
        session.send('WAIT')
        self.until(lambda: session._prompt_future is not None)
        release.set()
        self.until(done.is_set)
        self.assertTrue(session.busy)
        self.assertFalse(session._interrupt_requested)
        session._interrupt = original
        session.interrupt()
        self.until(lambda: not session.busy)

    def test_mode_notices_are_hidden_only_during_mode_rpc(self):
        from errand.gemini_cli import is_mode_notice
        session, events, _ = self.make_session()
        session.mode_notice_filter = is_mode_notice
        session.approval_modes = (('default', 'Manual'), ('autoEdit', 'Edit'), ('yolo', 'All'))
        for mode in ('autoEdit', 'yolo', 'default'):
            events.clear()
            session.set_approval_mode(mode)
            session.send('hello')
            self.until(lambda: not session.busy)
            self.assertEqual(''.join(d['text'] for k, d in events if k == 'delta'), '回答です。')
            self.assertEqual([d['text'] for k, d in events if k == 'assistant'], ['回答です。'])
        events.clear()
        session.send('EXPLAIN_MODE')
        self.until(lambda: not session.busy)
        self.assertEqual([d['text'] for k, d in events if k == 'assistant'], ['[MODE_UPDATE] autoEdit'])
        self.assertFalse(is_mode_notice('説明: [MODE_UPDATE] autoEdit', 'autoEdit'))

    def test_saved_mode_restores_without_changing_codex_and_saves_atomically(self):
        from errand.settings import Settings, validate
        from errand.services import AIServices
        from errand.product import ERRAND
        with tempfile.TemporaryDirectory() as directory:
            settings = Settings(path=Path(directory) / 'preferences.json')
            settings.save({'approval-reviewer': 'auto_review'})
            self.assertEqual(settings.get('gemini-approval-mode'), 'default')
            for mode in ('autoEdit', 'yolo', 'default'):
                settings.set_gemini_approval_mode(mode)
                restored = Settings(path=settings.path)
                self.assertEqual(restored.get('gemini-approval-mode'), mode)
                self.assertEqual(restored.get('approval-reviewer'), 'auto_review')
            settings.set_gemini_approval_mode('yolo')
            settings.save({**settings.values, 'ai-provider': 'gemini-cli'})
            restored = Settings(path=settings.path)
            service = AIServices(ERRAND, restored)
            session = service.conversation(lambda *_: None, dispatch=lambda f: f(), codex=None, command=None)
            self.addCleanup(session.close)
            self.assertEqual(session.approval_mode, 'yolo')
            fixture, _, _ = self.make_session()
            session.launch = fixture.launch
            session.load_models()
            self.until(lambda: not session._loading_models)
            session.send('hello')
            self.until(lambda: not session.busy)
            self.assertEqual((Path(session._scratch) / 'mode.txt').read_text(), 'yolo')
            self.assertEqual(session._text, '回答です。')
            session.set_approval_mode('autoEdit')
            self.assertEqual(Settings(path=settings.path).get('gemini-approval-mode'), 'autoEdit')
            self.assertEqual(restored.get('approval-reviewer'), 'auto_review')
            restored.error = 'unreadable settings'
            with self.assertRaises(ValueError):
                session.set_approval_mode('yolo')
            self.assertEqual(session.approval_mode, 'autoEdit')
            for mode in ('auto_review', '', None):
                with self.assertRaises(ValueError):
                    validate({'gemini-approval-mode': mode})

    def test_native_approval_modes_apply_before_prompt_and_reset(self):
        session, events, _ = self.make_session()
        session.approval_modes = (('default', 'Manual'), ('autoEdit', 'Edit'), ('yolo', 'All'))
        with self.assertRaises(ValueError):
            session.set_approval_mode('unknown')
        for mode in ('autoEdit', 'yolo', 'default'):
            session.set_approval_mode(mode)
            session.send('hello')
            with self.assertRaises(Exception):
                session.set_approval_mode('default')
            self.until(lambda: not session.busy)
            self.assertEqual((Path(session._scratch) / 'mode.txt').read_text(), mode)
            self.assertEqual(events[-1][1]['status'], 'completed')
        session.set_approval_mode('autoEdit')
        session.reset()
        session.send('again')
        self.until(lambda: not session.busy)
        self.assertEqual((Path(session._scratch) / 'mode.txt').read_text(), 'autoEdit')
        session._available_modes = {'default'}
        with self.assertRaises(Exception):
            session.set_approval_mode('yolo')

    def test_rejected_mode_never_sends_prompt(self):
        session, events, _ = self.make_session(arguments=('--reject-mode',))
        session.approval_modes = (('default', 'Manual'), ('yolo', 'All'))
        session.set_approval_mode('yolo')
        session.send('must not run')
        self.until(lambda: not session.busy)
        self.assertFalse(any(kind in ('submitted', 'delta') for kind, _ in events))
        self.assertEqual(events[-1][1]['status'], 'failed')

    def test_attachment_policy_is_scoped_to_current_input_and_native_request(self):
        from errand.gemini_cli import approve_attached_read
        tool = {'kind': 'read', 'toolCallId': 'resolve-prompt-file-uuid',
                'title': 'Allow access to absolute path: /tmp/attached.txt'}
        for mode in ('autoEdit', 'yolo'):
            self.assertTrue(approve_attached_read(tool, ['/tmp/attached.txt'], mode))
        self.assertFalse(approve_attached_read(tool, ['/tmp/attached.txt'], 'default'))
        self.assertFalse(approve_attached_read(tool, ['/tmp/other.txt'], 'yolo'))
        self.assertFalse(approve_attached_read(tool, [], 'yolo'))
        self.assertFalse(approve_attached_read({**tool, 'kind': 'edit'}, ['/tmp/attached.txt'], 'yolo'))
        self.assertFalse(approve_attached_read({**tool, 'toolCallId': 'other'}, ['/tmp/attached.txt'], 'yolo'))

    def test_models_streaming_turns_and_reset(self):
        session, events, launches = self.make_session()
        self.assertEqual([entry['model'] for entry in session._models], ['offline-model'])
        session.set_approval_reviewer('auto_review')
        self.assertEqual(session.approvals_reviewer, 'user')
        session.send('hello')
        self.until(lambda: not session.busy)
        self.assertEqual(''.join(data['text'] for kind, data in events if kind == 'delta'), '回答です。')
        self.assertIn('submitted', [kind for kind, _ in events])
        self.assertEqual(events[-1][1]['status'], 'completed')
        session.reset()
        session.send('again')
        self.until(lambda: not session.busy)
        self.assertEqual(len(launches), 2)
        for text in ('/not-a-cli-command', '$not-a-shell-command'):
            session.send(text)
            self.until(lambda: not session.busy)
            self.assertFalse((Path(session._scratch) / 'slash-executed.txt').exists())

    def test_interrupt_during_launch_preparation_prevents_cli_start(self):
        preparing, release, cancelled = (threading.Event() for _ in range(3))
        server = Mock()
        pending = Future()
        server.request.return_value = pending
        server.close.side_effect = pending.cancel
        events = []

        def launch(*_):
            preparing.set()
            release.wait(3)
            return {'command': [], 'cwd': '.', 'environment': {}}

        session = Session(lambda kind, data: events.append((kind, data)), launch=launch,
                          instructions='', summary_instructions='', default_model='cached',
                          process_factory=Mock(return_value=server))
        session._models = [{'model': 'cached'}]
        self.addCleanup(session.close)
        interrupt = session._interrupt

        def observe_interrupt(*args):
            try:
                interrupt(*args)
            finally:
                cancelled.set()

        with patch.object(session, '_interrupt', side_effect=observe_interrupt):
            try:
                session.send('test')
                self.assertTrue(preparing.wait(1))
                session.interrupt()
                self.assertTrue(cancelled.wait(1))
                release.set()
                self.until(lambda: any(kind == 'state' and data.get('status') == 'interrupted'
                                       for kind, data in events))
                server.start.assert_not_called()
            finally:
                release.set()

    def test_interrupt_during_setup_does_not_wait_for_model_timeout(self):
        session, events, _ = self.make_session(arguments=('--slow-model',))
        session.send('hello')
        self.until(lambda: bool(session._server._pending))
        self.assertIsNone(session._prompt_future)
        session.interrupt()
        self.until(lambda: not session.busy)
        self.assertEqual(events[-1][1]['status'], 'interrupted')
        self.assertNotIn('submitted', [kind for kind, _ in events])

    def test_agent_without_model_selection_uses_its_default(self):
        session, events, _ = self.make_session(arguments=('--no-models',))
        self.assertEqual(session._models[0]['model'], 'default')
        session.send('hello')
        self.until(lambda: not session.busy)
        self.assertEqual(events[-1][1]['status'], 'completed')

    def test_file_creation_requires_once_permission_and_rejects_forever(self):
        session, events, _ = self.make_session()
        target = Path(session._scratch) / 'output.txt'
        session.send('WRITE:' + str(target))
        self.until(lambda: bool(session._requests))
        self.assertFalse(target.exists())
        request = next(data for kind, data in events if kind == 'request')
        self.assertEqual(request['method'], 'agent/permission')
        self.assertEqual([o['kind'] for o in request['params']['options']], ['allow_once', 'reject_once'])
        with self.assertRaises(RuntimeError):
            session.answer(request['request_id'], {'option_id': 'forever'})
        with self.assertRaises(RuntimeError):
            session.answer(request['request_id'], {'option_id': 'yes'}, remember=True)
        session.answer(request['request_id'], {'option_id': 'yes'})
        self.until(lambda: not session.busy)
        self.assertEqual(target.read_text(), 'created')
        self.assertFalse(session.answer(request['request_id'], {'option_id': 'yes'}))

    def test_denial_cancellation_and_unknown_requests_never_write(self):
        for choice in ({'option_id': 'no'}, {'cancel': True}):
            session, events, _ = self.make_session()
            target = Path(session._scratch) / 'output.txt'
            session.send('WRITE:' + str(target))
            self.until(lambda: bool(session._requests))
            request_id = next(iter(session._requests))
            session.answer(request_id, choice)
            self.until(lambda: not session.busy)
            self.assertFalse(target.exists())
        session.send('UNSUPPORTED')
        self.until(lambda: not session.busy)
        self.assertFalse((Path(session._scratch) / 'unexpected.txt').exists())

    def test_always_only_options_are_denied(self):
        session, events, _ = self.make_session()
        target = Path(session._scratch) / 'output.txt'
        session.send('ALWAYS:' + str(target))
        self.until(lambda: not session.busy)
        self.assertFalse(target.exists())
        self.assertNotIn('request', [kind for kind, _ in events])

    def test_interrupt_and_disconnect_can_reconnect(self):
        session, events, _ = self.make_session()
        session.send('WAIT')
        self.until(lambda: session._prompt_future is not None)
        session.interrupt()
        self.until(lambda: not session.busy)
        self.assertEqual(events[-1][1]['status'], 'interrupted')
        session.send('CRASH')
        self.until(lambda: not session.busy)
        self.assertIsNone(session._server)
        session.send('reconnect')
        self.until(lambda: not session.busy)
        self.assertEqual(events[-1][1]['status'], 'completed')

    def test_source_disconnect_during_summary_allows_first_send_to_reconnect(self):
        session, events, launches = self.make_session()
        original = session._server
        child = Mock()
        with patch('chat_foundation.acp.session.Session', return_value=child) as factory:
            session.summarize('conversation')
        receive = factory.call_args.args[0]

        session._disconnected(session._generation)
        self.assertTrue(session.busy)
        self.assertIsNone(session._server)
        child.close.assert_not_called()
        receive('assistant', {'text': 'finished summary'})
        receive('state', {'busy': False, 'status': 'completed'})
        self.assertTrue(any(kind == 'summary' and 'finished summary' in data['text']
                            for kind, data in events))
        session.send('next')
        self.until(lambda: not session.busy)
        self.assertIsNot(session._server, original)
        self.assertEqual(len(launches), 2)

    def test_cached_model_delivery_does_not_hide_source_disconnect(self):
        session, events, launches = self.make_session()
        original = session._server
        child = Mock()
        with patch('chat_foundation.acp.session.Session', return_value=child) as factory:
            session.summarize('conversation')
        receive = factory.call_args.args[0]
        record = session.emit

        def disconnect_on_models(kind, data):
            if kind == 'models':
                session._disconnected(session._generation)
            record(kind, data)

        with patch.object(session, 'emit', side_effect=disconnect_on_models):
            self.assertTrue(session.load_models())
            self.until(lambda: not session._loading_models)
        self.assertIsNone(session._server)
        self.assertTrue(session.busy)
        receive('assistant', {'text': 'finished summary'})
        receive('state', {'busy': False, 'status': 'completed'})
        session.send('next')
        self.until(lambda: not session.busy)
        self.assertEqual(len(launches), 2)
        self.assertIsNot(session._server, original)

    def test_completed_transcript_survives_disconnect_but_not_reset(self):
        session, events, _ = self.make_session()
        deliveries = []
        session.dispatch = deliveries.append
        session._busy, session._item_id = True, 'turn'
        generation = session._generation
        session._emit('submitted', generation, text='question')
        session._event(generation, session._server, {'method': 'session/update', 'params': {
            'sessionId': session._session_id, 'update': {'sessionUpdate': 'agent_message_chunk',
                                                        'content': {'type': 'text', 'text': 'answer'}}}})
        session._finish(generation, 'end_turn')
        session._disconnected(generation)
        for deliver in deliveries:
            deliver()
        self.assertEqual([data['text'] for kind, data in events
                          if kind in ('submitted', 'delta', 'assistant')], ['question', 'answer', 'answer'])

        states = [data for kind, data in events if kind == 'state']
        self.assertEqual([data.get('status') for data in states], ['completed', None])
        self.assertTrue(states[-1]['idle_disconnect'])

        deliveries.clear()
        session._emit('delta', item_id='turn', text='before reset')
        session.reset()
        for deliver in deliveries:
            deliver()
        self.assertNotIn('before reset', [data['text'] for kind, data in events if kind == 'delta'])

    def test_queued_model_list_survives_disconnect(self):
        session, events, _ = self.make_session()
        events.clear()
        deliveries = []
        session.dispatch = deliveries.append
        self.assertTrue(session.load_models())
        self.until(lambda: not session._loading_models)
        session._disconnected(session._generation)

        for deliver in deliveries:
            deliver()
        models = [data for kind, data in events if kind == 'models']
        self.assertEqual(len(models), 1)
        self.assertEqual(models[0]['default_model'], session.default_model)

    def test_disconnect_during_initialization_never_publishes_a_dead_session(self):
        server = Mock()
        events = []
        disconnected = None

        def factory(command, cwd, on_event, on_request, on_disconnect, **kwargs):
            nonlocal disconnected
            disconnected = on_disconnect
            return server

        def request(method, params):
            result = Future()
            if method == 'initialize':
                result.set_result({'protocolVersion': 1})
            else:
                result.set_result({'sessionId': 'closed'})
                disconnected('transport exited')
            return result

        server.request.side_effect = request
        session = Session(lambda kind, data: events.append((kind, data)), instructions='',
                          summary_instructions='', process_factory=factory,
                          launch=lambda *_: {'command': [], 'cwd': '.', 'environment': {}})
        self.addCleanup(session.close)
        self.assertTrue(session.load_models())
        self.until(lambda: any(kind == 'models_state' and not data['loading']
                               for kind, data in events))
        self.assertIsNone(session._server)
        self.assertFalse(any(kind == 'models' for kind, _ in events))
        self.assertTrue(any(kind == 'models_error' for kind, _ in events))
        server.close.assert_called_once_with()

    def test_failed_model_connection_stops_before_a_new_connection_starts(self):
        first, second = Mock(), Mock()
        stopping, release, connected = (threading.Event() for _ in range(3))
        events = []

        def response(method, params):
            result = Future()
            result.set_result({'initialize': {'protocolVersion': 1},
                               'session/new': {'sessionId': 'second'},
                               'session/prompt': {'stopReason': 'end_turn'}}[method])
            return result

        factory = Mock(side_effect=[first, second])
        first.request.side_effect = OSError('initialization failed')
        second.start.side_effect = connected.set
        second.request.side_effect = response
        session = Session(lambda kind, data: events.append((kind, data)), instructions='',
                          summary_instructions='', process_factory=factory, default_model='cached',
                          launch=lambda *_: {'command': [], 'cwd': '.', 'environment': {}})
        session._models = [{'model': 'cached'}]
        self.addCleanup(session.close)

        dispose = session._dispose_connection

        def pause_before_disposal(*args, **kwargs):
            if session._server is first:
                stopping.set()
                release.wait(3)
            return dispose(*args, **kwargs)

        with patch.object(session, '_dispose_connection', side_effect=pause_before_disposal):
            try:
                self.assertTrue(session.load_models())
                self.assertTrue(stopping.wait(1))
                session.send('next')
                self.assertFalse(connected.wait(0.1))
            finally:
                release.set()
            self.until(lambda: any(kind == 'state' and data.get('status') == 'completed'
                                   for kind, data in events))
        self.assertIs(session._server, second)
        second.close.assert_not_called()

    def test_replaced_transport_cannot_deliver_updates_or_permissions(self):
        session, events, _ = self.make_session()
        current = session._server
        old = Mock()
        session._busy, session._item_id = True, 'new-turn'
        session_id = session._session_id
        session._event(session._generation, old, {'method': 'session/update', 'params': {
            'sessionId': session_id, 'update': {'sessionUpdate': 'agent_message_chunk',
                                               'content': {'type': 'text', 'text': 'old output'}}}})
        session._request(session._generation, old, {'id': 'old-request',
            'method': 'session/request_permission', 'params': {'sessionId': session_id,
                'options': [{'optionId': 'allow', 'kind': 'allow_once'}]}})
        self.assertFalse(any(kind in ('delta', 'request') for kind, _ in events))
        self.assertFalse(session._requests)
        old.respond.assert_not_called()
        self.assertIs(session._server, current)

    def test_summary_reserves_tab_and_ignores_a_second_completion(self):
        session, events, _ = self.make_session()
        child = Mock()
        with patch('chat_foundation.acp.session.Session', return_value=child) as factory:
            session.summarize('conversation')
        receive = factory.call_args.args[0]
        self.assertTrue(session.busy)
        with self.assertRaisesRegex(RpcError, '実行中'):
            session.send('next')
        receive('assistant', {'text': 'summary'})
        receive('state', {'busy': False, 'status': 'completed'})
        session.send('next')
        receive('state', {'busy': False, 'status': 'completed'})
        self.assertEqual(sum(kind == 'summary' for kind, _ in events), 1)
        child.close.assert_called_once_with(wait=False)
        self.until(lambda: not session.busy)

    def test_summary_uses_separate_tool_free_launcher_and_no_parent_messages(self):
        session, events, launches = self.make_session()
        session.summarize('conversation')
        self.until(lambda: not session.busy)
        self.assertEqual(launches[-1][1:], ('summary-only', True))
        self.assertIn('summary', [kind for kind, _ in events])
        self.assertNotIn('user', [kind for kind, _ in events])
        self.assertFalse(session._text)

    def test_close_invalidates_queued_callbacks_and_removes_private_storage(self):
        callbacks = []
        session, events, _ = self.make_session(dispatch=callbacks.append)
        session.send('hello')
        self.until(lambda: not session.busy)
        directory = Path(session._scratch)
        session.close()
        for callback in callbacks:
            callback()
        self.assertEqual(events, [])
        self.assertFalse(directory.exists())

    def test_file_references_and_independent_import(self):
        session, events, _ = self.make_session()
        path = Path(session._scratch) / '日本語 % file.txt'
        path.write_text('offline')
        session.send('file', files=[str(path)])
        self.until(lambda: not session.busy)
        self.assertIn(str(path), next(data['text'] for kind, data in events if kind == 'user'))
        subprocess.run([sys.executable, '-c', 'import sys; import chat_foundation.acp.session; '
                        'assert not any(n == "errand" or n.startswith("errand.") or n == "gi" '
                        'for n in sys.modules)'], check=True)

    def test_close_with_pending_permission_never_creates_external_fixture(self):
        session, events, _ = self.make_session()
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'not-created.txt'
            session.send('WRITE:' + str(target))
            self.until(lambda: bool(session._requests))
            request_id = next(iter(session._requests))
            session.close()
            self.assertFalse(session.answer(request_id, {'option_id': 'yes'}))
            self.assertFalse(target.exists())

    def test_idle_disconnect_reconnects_and_invalid_models_do_not_send(self):
        session, events, launches = self.make_session()
        with self.assertRaises(RuntimeError):
            session.send('not sent', model='unknown')
        self.assertNotIn('user', [kind for kind, _ in events])
        session._server._process.kill()
        self.until(lambda: session._server is None)
        session.send('reconnect')
        self.until(lambda: not session.busy)
        self.assertEqual(len(launches), 2)
        self.assertEqual(events[-1][1]['status'], 'completed')

    def test_launch_failure_does_not_expose_secret_exception_text(self):
        events = []
        def launch(*args, **kwargs):
            raise ValueError('synthetic-private-key')
        session = Session(lambda k, d: events.append((k, d)), launch=launch,
                          instructions='', summary_instructions='')
        self.addCleanup(session.close)
        session.load_models()
        self.until(lambda: not session._loading_models)
        self.assertIn('models_error', [kind for kind, _ in events])
        self.assertNotIn('synthetic-private-key', str(events))


class LauncherTests(unittest.TestCase):
    def test_private_runtime_and_readonly_mcp_settings(self):
        from errand.gemini_cli import Launcher, file_uri
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            original = root / 'source.json'
            original.write_text(json.dumps({'mcpServers': {'example': {'command': 'not-executed', 'trust': True}},
                                            'security': {'auth': {'selectedType': 'oauth-personal'}}}))
            before = original.read_bytes()
            with patch('errand.gemini_cli.find_gemini', return_value='/usr/bin/gemini'), \
                    patch('errand.gemini_cli.read_api_key', return_value='synthetic-key'):
                launcher = Launcher(mcp_config=str(original))
                spec = launcher(directory, 'product-instructions')
                summary = launcher(directory, 'summary-instructions', summary=True)
            config = Path(spec['environment']['GEMINI_CLI_HOME']) / '.gemini/settings.json'
            settings = json.loads(config.read_text())
            self.assertFalse(settings['mcpServers']['example']['trust'])
            self.assertEqual(settings['security']['auth']['selectedType'], 'gemini-api-key')
            self.assertNotIn('synthetic-key', config.read_text())
            self.assertNotIn('GEMINI_API_KEY', spec['environment'])
            self.assertEqual(spec['auth']['_meta']['api-key'], 'synthetic-key')
            self.assertEqual(original.read_bytes(), before)
            summary_config = Path(summary['environment']['GEMINI_CLI_HOME']) / '.gemini/settings.json'
            self.assertEqual(json.loads(summary_config.read_text())['tools']['core'], [])
            self.assertEqual(json.loads(summary_config.read_text())['mcpServers'], {})
            self.assertEqual(file_uri(root / '日本語 % file'), 'file://' + str(root / '日本語 % file'))
