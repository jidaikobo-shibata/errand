from concurrent.futures import Future
from pathlib import Path
import json
import shutil
import sys
import threading
import time
import unittest
from unittest.mock import Mock, PropertyMock, patch

from errand.protocol import CodexMissing, RpcError, server_command
from errand.session import Session
from chat_foundation.codex.session import Session as SharedSession

ROOT = Path(__file__).resolve().parent.parent

class SessionTests(unittest.TestCase):
    def test_submission_is_published_before_early_completion(self):
        session = self.session
        server = Mock()
        session._server, session._thread_id = server, "thread"

        def start(method, params):
            self.assertEqual(method, "turn/start")
            session._event(session._generation, {"method": "turn/completed", "params": {
                "turn": {"id": "turn", "status": "completed"}}})
            self.assertTrue(session.busy)
            result = Future()
            result.set_result({"turn": {"id": "turn", "status": "inProgress"}})
            return result

        server.request.side_effect = start
        session.send("quick")
        self.finished()
        relevant = [kind for kind, data in self.events
                    if kind == "submitted" or (kind == "state" and not data["busy"])]
        self.assertEqual(relevant, ["submitted", "state"])

    def test_previous_completion_does_not_finish_a_new_submission(self):
        session = self.session
        server = Mock()
        session._server, session._thread_id = server, "thread"
        previous = {"method": "turn/completed", "params": {"turn": {"id": "old", "status": "completed"}}}

        def start(*_):
            session._event(session._generation, previous)
            result = Future()
            result.set_result({"turn": {"id": "new", "status": "inProgress"}})
            return result

        server.request.side_effect = start
        session.send("next")
        self.wait(lambda: session._turn_id == "new")
        previous_start = {"method": "turn/started", "params": {"turn": {"id": "old"}}}
        session._event(session._generation, previous_start)
        session._event(session._generation, previous)
        self.assertEqual(session._turn_id, "new")
        self.assertTrue(session.busy)
        session._event(session._generation, {"method": "turn/completed", "params": {
            "turn": {"id": "new", "status": "completed"}}})
        self.finished()
        session._event(session._generation, previous_start)
        self.assertIsNone(session._turn_id)

    def test_interrupt_during_command_discovery_prevents_codex_start(self):
        session = self.session
        preparing, release = threading.Event(), threading.Event()
        server = Mock()

        def command():
            preparing.set()
            release.wait(3)
            return ['fixture']

        with patch.object(session, '_server_command', side_effect=command), \
                patch('chat_foundation.codex.session.AppServer', return_value=server):
            try:
                session.send('test')
                self.assertTrue(preparing.wait(1))
                session.interrupt()
                release.set()
                self.finished()
                server.start.assert_not_called()
                self.assertTrue(any(kind == 'state' and data.get('status') == 'interrupted'
                                    for kind, data in self.events))
            finally:
                release.set()

    def test_interrupt_stops_codex_while_initialization_is_pending(self):
        session = self.session
        pending, release = threading.Event(), threading.Event()
        server = Mock()
        server.close.side_effect = release.set

        def initialize(*args, **kwargs):
            pending.set()
            release.wait(3)
            raise OSError("connection closed")

        with patch('chat_foundation.codex.session.AppServer', return_value=server), \
                patch.object(session, '_initialize', side_effect=initialize):
            try:
                session.send('test')
                self.assertTrue(pending.wait(1))
                session.interrupt()
                self.finished()
                server.close.assert_called_once_with()
                self.assertTrue(any(kind == 'state' and data.get('status') == 'interrupted'
                                    for kind, data in self.events))
                self.assertFalse(any(kind == 'submitted' for kind, _ in self.events))
            finally:
                release.set()

    def test_interrupt_stops_initialization_when_both_workers_are_occupied(self):
        session = self.session
        loading, release_models, initializing, release_init = (threading.Event() for _ in range(4))
        server = Mock()
        server.close.side_effect = release_init.set

        def load_models():
            loading.set()
            release_models.wait(3)

        def initialize(*args, **kwargs):
            initializing.set()
            release_init.wait(3)
            raise OSError("connection closed")

        with patch('chat_foundation.codex.session.AppServer', return_value=server), \
                patch.object(session, '_load_models', side_effect=load_models), \
                patch.object(session, '_initialize', side_effect=initialize):
            try:
                self.assertTrue(session.load_models())
                self.assertTrue(loading.wait(1))
                session.send('test')
                self.assertTrue(initializing.wait(1))
                session.interrupt()
                self.assertTrue(release_init.wait(1))
                self.finished()
                self.assertFalse(release_models.is_set())
                server.close.assert_called_once_with()
            finally:
                release_models.set()
                release_init.set()

    def test_early_interrupt_waits_for_confirmed_turn_id(self):
        session = self.session
        server = Mock()
        session._server, session._thread_id = server, "thread"
        starting, release = threading.Event(), threading.Event()

        def request(method, params):
            result = Future()
            if method == "turn/start":
                starting.set()
                release.wait(3)
                result.set_result({"turn": {"id": "new", "status": "inProgress"}})
            else:
                session._event(session._generation, {"method": "turn/completed", "params": {
                    "turn": {"id": params["turnId"], "status": "interrupted"}}})
                result.set_result({})
            return result

        server.request.side_effect = request
        try:
            session.send("next")
            self.assertTrue(starting.wait(1))
            session.interrupt()
            session._event(session._generation, {"method": "turn/started", "params": {"turn": {"id": "old"}}})
            self.assertIsNone(session._turn_id)
            release.set()
            self.finished()
            server.request.assert_called_with("turn/interrupt", {"threadId": "thread", "turnId": "new"})
        finally:
            release.set()

    def test_pending_interrupt_does_not_wait_for_early_approval_replay(self):
        session = self.session
        server = Mock()
        session._server, session._thread_id = server, "thread"
        replying, release, interrupted = (threading.Event() for _ in range(3))

        def request(method, params):
            response = Future()
            if method == "turn/start":
                session.interrupt()
                session._request(session._generation, {"id": "old-approval",
                    "method": "item/commandExecution/requestApproval",
                    "params": {"threadId": "thread", "turnId": "old"}})
                response.set_result({"turn": {"id": "new", "status": "inProgress"}})
            else:
                self.assertEqual((method, params["turnId"]), ("turn/interrupt", "new"))
                interrupted.set()
                response.set_result({})
            return response

        def reject(_):
            replying.set()
            release.wait(3)

        server.request.side_effect = request
        server.reject.side_effect = reject
        try:
            session.send("test")
            self.assertTrue(replying.wait(1))
            self.assertTrue(interrupted.wait(1))
        finally:
            release.set()

    def test_scoped_approvals_wait_for_turn_and_reject_stale_ids(self):
        session = self.session
        server = Mock()
        session._server, session._thread_id = server, "thread"

        def approval(request_id, turn_id, thread_id="thread"):
            session._request(session._generation, {"id": request_id,
                "method": "item/commandExecution/requestApproval",
                "params": {"turnId": turn_id, "threadId": thread_id}})

        def start(*_):
            approval("old", "old")
            approval("new", "new")
            approval("other-thread", "new", "other")
            self.assertFalse(any(kind == "request" for kind, _ in self.events))
            result = Future()
            result.set_result({"turn": {"id": "new", "status": "inProgress"}})
            return result

        server.request.side_effect = start
        session.send("next")
        self.wait(lambda: any(kind == "request" for kind, _ in self.events))
        approval("late", "old")
        shown = [data["request_id"] for kind, data in self.events if kind == "request"]
        self.assertEqual(shown, ["new"])
        self.assertEqual([call.args[0] for call in server.reject.call_args_list],
                         ["other-thread", "old", "late"])

    def test_turn_scoped_updates_only_reach_the_matching_answer(self):
        session = self.session
        server = Mock()
        session._server, session._thread_id = server, "thread"

        def update(turn_id, text):
            session._event(session._generation, {"method": "item/agentMessage/delta", "params": {
                "turnId": turn_id, "itemId": "item", "delta": text}})

        def start(*_):
            update("old", "old")
            update("new", "first")
            self.assertFalse(any(kind == "delta" for kind, _ in self.events))
            result = Future()
            result.set_result({"turn": {"id": "new", "status": "inProgress"}})
            return result

        server.request.side_effect = start
        session.send("next")
        self.wait(lambda: any(kind == "delta" for kind, _ in self.events))
        update("old", "late")
        update("new", "second")
        self.assertEqual([data["text"] for kind, data in self.events if kind == "delta"], ["first", "second"])

    def test_start_response_without_turn_id_preserves_unsubmitted_state(self):
        session = self.session
        server = Mock()
        session._server, session._thread_id = server, "thread"
        response = Future()
        response.set_result({"turn": {"status": "inProgress"}})
        server.request.return_value = response

        session.send("unsent")
        self.finished()
        self.assertFalse(session.busy)
        self.assertFalse(any(kind == "submitted" for kind, _ in self.events))
        self.assertTrue(any(kind == "error" and "依頼ID" in data["message"] for kind, data in self.events))
        server.close.assert_called_once_with()

    def test_resolved_early_approval_is_never_replayed(self):
        for resolve_during_replay in (False, True):
            with self.subTest(resolve_during_replay=resolve_during_replay):
                session = self.session
                server = Mock()
                session._server, session._thread_id = server, "thread"
                approval = {"id": "approval", "method": "item/commandExecution/requestApproval",
                            "params": {"threadId": "thread", "turnId": "turn"}}
                generation = session._generation
                original_request = session._request

                def resolve():
                    session._event(generation, {"method": "serverRequest/resolved",
                                                "params": {"requestId": "approval"}})

                def request(generation, message, *, replay_submission=None):
                    if replay_submission is not None:
                        resolve()
                    return original_request(generation, message, replay_submission=replay_submission)

                def start(*_):
                    original_request(generation, approval)
                    if not resolve_during_replay:
                        resolve()
                    response = Future()
                    response.set_result({"turn": {"id": "turn"}})
                    return response

                session._busy = True
                server.request.side_effect = start
                with patch.object(session, "_request", side_effect=request):
                    session._send(generation, "test")
                self.assertNotIn("approval", session._requests)
                self.assertFalse(any(kind == "request" for kind, _ in self.events))
                server.reject.assert_not_called()

    def test_failed_late_rejection_does_not_disconnect_next_submission(self):
        session = self.session
        server = Mock()
        session._server, session._thread_id, session._busy = server, "thread", True

        def start(*_):
            session._request(0, {"id": "approval", "method": "item/commandExecution/requestApproval",
                                 "params": {"threadId": "thread", "turnId": "old"}})
            response = Future()
            response.set_result({"turn": {"id": "old", "status": "completed"}})
            return response

        def reject(*_):
            session.send("next")
            raise OSError("late reply failed")

        server.request.side_effect = start
        server.reject.side_effect = reject
        with patch.object(session._pool, "submit") as submit:
            session._send(0, "first")
        submit.assert_called_once()
        self.assertIs(session._server, server)
        self.assertTrue(session.busy)
        server.close.assert_not_called()

    def test_old_approval_replay_cannot_be_adopted_by_next_submission(self):
        session = self.session
        server = Mock()
        session._server, session._thread_id, session._busy = server, "thread", True

        def start(*_):
            response = Future()
            if session._submission_id == 0:
                for request_id in ("old-1", "old-2"):
                    session._request(0, {"id": request_id, "method": "item/commandExecution/requestApproval",
                                         "params": {"threadId": "thread", "turnId": "old"}})
                response.set_result({"turn": {"id": "old", "status": "completed"}})
            else:
                response.set_result({"turn": {"id": "new", "status": "inProgress"}})
            return response

        def reject(request_id):
            if request_id == "old-1":
                session.send("next")
                session._starting_turn = True
            else:
                raise OSError("old reply failed")

        server.request.side_effect = start
        server.reject.side_effect = reject
        with patch.object(session._pool, "submit"):
            session._send(0, "first")
        self.assertFalse(session._early_requests)
        session._send(0, "next", 1)
        self.assertEqual(session._turn_id, "new")
        self.assertIs(session._server, server)
        self.assertTrue(session.busy)
        self.assertEqual([call.args[0] for call in server.reject.call_args_list], ["old-1", "old-2"])
        server.close.assert_not_called()

    def test_concurrent_sends_only_accept_one_prompt(self):
        session = self.session
        validation = threading.Barrier(2)
        outcomes = []

        class Models:
            def __iter__(self):
                validation.wait(timeout=3)
                return iter([{"model": "fake"}])

        def send(text):
            try:
                session.send(text, model="fake")
            except RpcError as error:
                outcomes.append(str(error))
            else:
                outcomes.append("accepted")

        session._models = Models()
        senders = [threading.Thread(target=send, args=(text,)) for text in ("first", "second")]
        with patch.object(session._pool, "submit") as submit:
            for sender in senders:
                sender.start()
            for sender in senders:
                sender.join(timeout=4)
        self.assertEqual(outcomes.count("accepted"), 1)
        self.assertEqual(sum("実行中" in outcome for outcome in outcomes), 1)
        submit.assert_called_once()

    def test_approval_does_not_show_previous_turn_item_details(self):
        session = self.session
        server = Mock()
        session._server, session._thread_id = server, "thread"
        session._event(0, {"method": "item/completed", "params": {
            "item": {"id": "shared", "type": "commandExecution", "command": "previous command"}}})

        with patch.object(session._pool, "submit"):
            session.send("next")
        session._request(0, {"id": "approval", "method": "item/commandExecution/requestApproval",
                             "params": {"threadId": "thread", "itemId": "shared", "command": "new command"}})
        approval = next(data["params"] for kind, data in self.events if kind == "request")
        self.assertEqual(approval["command"], "new command")
        self.assertEqual(approval["item"], {})

    def test_reset_cannot_discard_a_submission_that_started_while_waiting_for_lock(self):
        session = self.session
        waiting, release = threading.Event(), threading.Event()
        original_lock = session._lock
        errors = []

        class DelayedLock:
            def __enter__(self):
                if threading.current_thread() is resetter:
                    waiting.set()
                    release.wait(3)
                return original_lock.__enter__()

            def __exit__(self, *args):
                return original_lock.__exit__(*args)

        def reset():
            try:
                session.reset()
            except RpcError as error:
                errors.append(str(error))

        resetter = threading.Thread(target=reset)
        with patch.object(session, "_lock", DelayedLock()), patch.object(session._pool, "submit"):
            resetter.start()
            try:
                self.assertTrue(waiting.wait(1))
                session.send("next")
            finally:
                release.set()
                resetter.join(timeout=4)
        self.assertEqual(len(errors), 1)
        self.assertIn("実行中", errors[0])
        self.assertTrue(session.busy)
        self.assertEqual(session._generation, 0)

    def test_summary_start_reserves_tab_against_concurrent_send(self):
        session = self.session
        constructing, release, sending = (threading.Event() for _ in range(3))
        errors = []
        summary = Mock()

        def make_summary(*args, **kwargs):
            constructing.set()
            release.wait(3)
            return summary

        def send():
            sending.set()
            try:
                session.send("next")
            except RpcError as error:
                errors.append(str(error))

        summarizer = threading.Thread(target=session.summarize, args=("conversation",))
        sender = threading.Thread(target=send)
        with patch("chat_foundation.codex.session.Session", side_effect=make_summary), \
                patch.object(session._pool, "submit") as submit:
            summarizer.start()
            try:
                self.assertTrue(constructing.wait(1))
                sender.start()
                self.assertTrue(sending.wait(1))
            finally:
                release.set()
                summarizer.join(timeout=4)
                if sender.ident is not None:
                    sender.join(timeout=4)
        self.assertEqual(len(errors), 1)
        self.assertIn("実行中", errors[0])
        submit.assert_not_called()
        summary.send.assert_called_once()

    def test_interrupt_keeps_the_original_summary_target(self):
        summary = Mock()
        with patch.object(SharedSession, "_summary", new_callable=PropertyMock, create=True) as current:
            current.side_effect = [summary, None]
            self.session.interrupt()
        summary.interrupt.assert_called_once_with()

    def test_summary_can_be_interrupted_as_soon_as_busy_is_announced(self):
        session = self.session
        child = Mock()

        def emit(kind, data):
            if kind == "state" and data["busy"]:
                child.send.assert_called_once()
                session.interrupt()

        session.emit = emit
        with patch("chat_foundation.codex.session.Session", return_value=child):
            session.summarize("conversation")
        child.interrupt.assert_called_once_with()

    def test_main_disconnect_does_not_abort_independent_summary(self):
        session = self.session
        session._server, session._thread_id = Mock(), "original"
        child = Mock()
        with patch("chat_foundation.codex.session.Session", return_value=child) as factory:
            session.summarize("conversation")
        receive = factory.call_args.args[0]

        session._disconnected(session._generation, "original connection ended")
        self.assertTrue(session.busy)
        self.assertIs(session._summary, child)
        child.close.assert_not_called()
        self.assertFalse(any(kind == "state" and not data["busy"] for kind, data in self.events))

        receive("assistant", {"item_id": "summary", "text": "finished summary"})
        receive("state", {"busy": False, "status": "completed"})
        self.assertFalse(session.busy)
        self.assertTrue(any(kind == "summary" and "finished summary" in data["text"]
                            for kind, data in self.events))
        child.close.assert_called_once_with(wait=False)

    def test_disconnect_keeps_queued_summary_busy_state_visible(self):
        session = self.session
        deliveries = []
        session.dispatch = deliveries.append
        session._server = Mock()
        child = Mock()
        with patch("chat_foundation.codex.session.Session", return_value=child):
            session.summarize("conversation")
        session._disconnected(session._generation, "original connection ended")

        for deliver in deliveries:
            deliver()
        states = [data for kind, data in self.events if kind == "state"]
        self.assertTrue(states and states[-1]["busy"])
        session.interrupt()
        child.interrupt.assert_called_once_with()

    def test_queued_summary_survives_disconnect_but_not_reset(self):
        session = self.session
        deliveries = []
        session.dispatch = deliveries.append

        def queue_summary():
            child = Mock()
            session._server = Mock()
            with patch("chat_foundation.codex.session.Session", return_value=child) as factory:
                session.summarize("conversation")
            receive = factory.call_args.args[0]
            receive("assistant", {"item_id": "summary", "text": "finished summary"})
            receive("state", {"busy": False, "status": "completed"})

        queue_summary()
        session._disconnected(session._generation, "old source ended")
        for deliver in deliveries:
            deliver()
        self.assertEqual(sum(kind == "summary" for kind, _ in self.events), 1)

        deliveries.clear()
        queue_summary()
        session.reset()
        for deliver in deliveries:
            deliver()
        self.assertEqual(sum(kind == "summary" for kind, _ in self.events), 1)

    def test_detached_source_stop_error_preserves_summary(self):
        session = self.session
        with patch.object(session, "_stop_server", return_value=False):
            session._stop_detached_server(Mock())
        error = next(data for kind, data in self.events if kind == "error")
        self.assertTrue(error["preserve_summary"])

    def test_failed_cli_stop_finishes_turn_and_retries_on_close(self):
        session = self.session
        server = Mock()
        server.request.side_effect = OSError("request failed")
        server.close.side_effect = [TimeoutError("stop timed out"), None]
        session._server = server
        scratch = Path(session._scratch)
        with self.assertLogs("chat_foundation.codex.session", level="ERROR"):
            session.send("test")
            self.finished()
        self.assertFalse(session.busy)
        self.assertTrue(any(kind == "error" and "停止を確認できません" in data["message"]
                            for kind, data in self.events))
        with self.assertRaisesRegex(RpcError, "停止を確認できません"):
            session.send("next")
        self.assertTrue(scratch.exists())
        session.close()
        self.assertEqual(server.close.call_count, 2)
        self.assertFalse(scratch.exists())

    def test_send_waiting_for_detached_server_reports_failed_stop(self):
        session = self.session
        server = Mock()
        waiting, release = threading.Event(), threading.Event()
        wait = session._wait_for_server_stops

        def wait_for_stop():
            waiting.set()
            return wait()

        def stop():
            server.close.side_effect = None
            release.wait(5)
            raise TimeoutError("stop timed out")

        server.close.side_effect = stop
        session._server = server
        with patch.object(session, "_wait_for_server_stops", side_effect=wait_for_stop), \
                self.assertLogs("chat_foundation.codex.session", level="ERROR"):
            try:
                session.reset()
                session.send("next")
                self.assertTrue(waiting.wait(1))
                release.set()
                self.finished()
            finally:
                release.set()
        state = next(data for kind, data in self.events if kind == "state" and not data["busy"])
        self.assertIn("停止を確認できません", state["message"])
        self.assertNotIn("再接続", state["message"])

    def test_failed_catalogue_stop_clears_loading_and_retries_on_close(self):
        session = self.session
        server = Mock()
        server.close.side_effect = [TimeoutError("stop timed out"), None]
        with patch("chat_foundation.codex.session.AppServer", return_value=server), \
                patch.object(session, "_initialize", side_effect=OSError("initialize failed")), \
                self.assertLogs("chat_foundation.codex.session", level="ERROR"):
            self.assertTrue(session.load_models())
            self.wait(lambda: any(kind == "models_state" and not data["loading"]
                                  for kind, data in self.events))
        self.assertFalse(session._loading_models)
        self.assertTrue(any(kind == "models_error" and "停止を確認できません" in data["message"]
                            for kind, data in self.events))
        session.close()
        self.assertEqual(server.close.call_count, 2)

    def test_close_stops_catalogue_and_keeps_directory_if_cli_still_fails(self):
        session = self.session
        server, catalogue = Mock(), Mock()
        server.close.side_effect = TimeoutError("stop timed out")
        session._server, session._catalogue_server = server, catalogue
        scratch = Path(session._scratch)
        self.addCleanup(shutil.rmtree, scratch, ignore_errors=True)
        with self.assertLogs("chat_foundation.codex.session", level="ERROR"):
            session.close()
        self.assertEqual(server.close.call_count, 2)
        catalogue.close.assert_called_once_with()
        self.assertTrue(scratch.is_dir())

    def test_interrupt_sends_at_most_one_request_per_turn(self):
        session = self.session
        server = Mock()
        completed = Future()
        completed.set_result({})
        server.request.return_value = completed
        session._server = server
        session._thread_id, session._turn_id = "thread", "turn"
        session._busy = session._interrupt_requested = True

        session._interrupt(session._generation, session._submission_id)
        session._interrupt(session._generation, session._submission_id)

        server.request.assert_called_once_with("turn/interrupt", {"threadId": "thread", "turnId": "turn"})

    def test_turn_id_arrival_does_not_extend_pending_interrupt_deadline(self):
        session = self.session
        server = Mock()
        reply = Future()
        reply.set_result({})
        server.request.return_value = reply
        session._server, session._thread_id = server, "thread"
        session._busy = session._starting_turn = session._interrupt_requested = True

        with patch('chat_foundation.codex.session.threading.Timer') as timer:
            session._interrupt(session._generation, session._submission_id)
            session._turn_id, session._starting_turn = "turn", False
            session._interrupt(session._generation, session._submission_id)
            timer.assert_called_once()
            callback = timer.call_args.args[1]
            callback(*timer.call_args.kwargs["args"])

        server.request.assert_called_once_with("turn/interrupt", {"threadId": "thread", "turnId": "turn"})
        server.close.assert_called_once_with()
        self.assertFalse(session.busy)

    def test_codex_completion_is_delivered_before_idle_disconnect_notice(self):
        session = self.session
        deliveries = []
        session.dispatch = deliveries.append
        server = session._server = Mock()
        session._thread_id, session._turn_id, session._busy = "thread", "turn", True
        generation = session._generation

        session._event(generation, {"method": "turn/completed", "params": {
            "turn": {"id": "turn", "status": "completed"}}})
        session._disconnected(generation, "connection ended")
        for deliver in deliveries:
            deliver()

        states = [data for kind, data in self.events if kind == "state"]
        self.assertEqual([data.get("status") for data in states], ["completed", None])
        self.assertTrue(states[-1]["idle_disconnect"])

    def test_forced_interrupt_keeps_queued_transcript_until_reset(self):
        session = self.session
        deliveries = []
        session.dispatch = deliveries.append
        server = session._server = Mock()
        session._thread_id, session._busy = "thread", True
        response = Future()
        response.set_result({"turn": {"id": "turn", "status": "inProgress"}})
        server.request.return_value = response
        session._send(session._generation, "draft")
        session._event(session._generation, {"method": "item/agentMessage/delta", "params": {
            "turnId": "turn", "itemId": "answer", "delta": "partial answer"}})
        session._interrupt_requested = True
        session._interrupt_deadline(server, session._generation, session._submission_id)
        for deliver in deliveries:
            deliver()
        self.assertEqual([data["text"] for kind, data in self.events if kind in ("submitted", "delta")],
                         ["draft", "partial answer"])

        deliveries.clear()
        session._emit("delta", item_id="answer", text="before reset")
        session.reset()
        for deliver in deliveries:
            deliver()
        self.assertNotIn("before reset", [data["text"] for kind, data in self.events if kind == "delta"])

    def test_interrupt_deadline_stops_cli_without_turn_start_response(self):
        session = self.session
        server = Mock()
        requested = threading.Event()
        pending = Future()

        def request(*_):
            requested.set()
            return pending

        server.request.side_effect = request
        server.close.side_effect = pending.cancel
        session._server, session._thread_id = server, "thread"

        with patch('chat_foundation.codex.session.INTERRUPT_TIMEOUT_SECONDS', 0.1):
            session.send("test")
            self.assertTrue(requested.wait(1))
            session.interrupt()
            self.finished()
        server.close.assert_called_once_with()
        self.assertFalse(session.busy)
        self.assertFalse(any(kind == "submitted" for kind, _ in self.events))

    def test_interrupt_deadline_stops_cli_without_completion_even_with_ack(self):
        session = self.session
        server = Mock()
        ack = Future()
        ack.set_result({})
        server.request.return_value = ack
        session._server = server
        session._thread_id, session._turn_id, session._busy = "thread", "turn", True

        with patch('chat_foundation.codex.session.INTERRUPT_TIMEOUT_SECONDS', 0.1):
            session.interrupt()
            self.finished()
        server.close.assert_called_once_with()
        self.assertIsNone(session._server)
        self.assertFalse(session.busy)
        self.assertTrue(any(kind == "state" and data.get("status") == "interrupted"
                            for kind, data in self.events))

    def test_blocked_interrupt_write_does_not_prevent_tab_close(self):
        session = self.session
        entered, release, closed = threading.Event(), threading.Event(), threading.Event()
        server = Mock()
        server.close.side_effect = release.set

        def blocked_write(method, params):
            entered.set()
            if not release.wait(5):
                raise AssertionError("interrupt write was not released")
            raise OSError("pipe closed")

        server.request.side_effect = blocked_write
        session._server = server
        session._thread_id, session._turn_id = "thread", "turn"
        session._busy = True

        def close():
            session.close()
            closed.set()

        closer = threading.Thread(target=close)
        try:
            session.interrupt()
            self.assertTrue(entered.wait(1))
            closer.start()
            self.assertTrue(closed.wait(1))
            server.close.assert_called_once_with()
        finally:
            release.set()
            if closer.ident is not None:
                closer.join(timeout=2)

    def test_background_answer_blocks_duplicate_writes_and_allows_close(self):
        session = self.session
        entered, release = threading.Event(), threading.Event()
        server = Mock()
        server.close.side_effect = release.set

        def blocked_reply(*_):
            entered.set()
            release.wait(5)

        session._server = server
        server.respond.side_effect = blocked_reply
        session._request(0, self.confirmation())
        result = {'action': 'accept', 'content': {}}
        try:
            self.assertTrue(session.answer_in_background('confirm', result, remember=True))
            self.assertTrue(entered.wait(1))
            self.assertFalse(session.answer_in_background('confirm', result, remember=True))
            self.assertFalse(session._mcp_confirmations)
            session.close()
            self.assertTrue(release.is_set())
            server.respond.assert_called_once_with('confirm', result)
        finally:
            release.set()

    def test_delayed_interrupt_does_not_cancel_the_next_submission(self):
        entered, release, done = threading.Event(), threading.Event(), threading.Event()
        original = self.session._interrupt
        def delayed(generation, submission_id):
            entered.set()
            release.wait(4)
            original(generation, submission_id)
            done.set()
        self.session._interrupt = delayed
        self.addCleanup(release.set)
        def until(test):
            deadline = time.monotonic() + 4
            while not test():
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.005)
        self.session.send('short')
        until(lambda: self.session._turn_id is not None)
        self.session.interrupt()
        until(entered.is_set)
        until(lambda: not self.session.busy)
        self.session.send('wait')
        until(lambda: self.session._turn_id is not None)
        release.set()
        until(done.is_set)
        self.assertTrue(self.session.busy)
        self.assertFalse(self.session._interrupt_requested)
        self.session._interrupt = original
        self.session.interrupt()
        until(lambda: not self.session.busy)

    def confirmation(self, request_id='confirm', **changes):
        return {'id': request_id, 'method': 'mcpServer/elicitation/request', 'params': {
            'mode': 'form', 'serverName': 'browser', 'message': 'Allow browser_click?',
            'requestedSchema': {'type': 'object', 'properties': {}}, **changes}}

    def test_blocked_remembered_reply_does_not_prevent_tab_close(self):
        session = self.session
        entered, release, closed = threading.Event(), threading.Event(), threading.Event()
        server = Mock()
        session._server = server
        server.close.side_effect = release.set
        session._request(0, self.confirmation())
        self.assertTrue(session.answer('confirm', {'action': 'accept', 'content': {}}, remember=True))

        def blocked_reply(*_):
            entered.set()
            release.wait(5)

        def close():
            session.close()
            closed.set()

        server.respond.side_effect = blocked_reply
        reader = threading.Thread(target=session._request, args=(0, self.confirmation('repeat')))
        closer = threading.Thread(target=close)
        reader.start()
        try:
            self.assertTrue(entered.wait(1))
            closer.start()
            self.assertTrue(closed.wait(1))
            server.close.assert_called_once_with()
        finally:
            release.set()
            reader.join(timeout=2)
            if closer.ident is not None:
                closer.join(timeout=2)

    def test_remembered_mcp_confirmation_is_exact_and_session_local(self):
        server = self.session._server = Mock()
        self.session._request(0, self.confirmation())
        self.assertTrue(self.session.answer('confirm', {'action': 'accept', 'content': {}}, remember=True))
        self.session._request(0, self.confirmation('repeat'))
        server.respond.assert_called_with('repeat', {'action': 'accept', 'content': {}})
        self.assertNotIn('repeat', self.session._requests)
        for request in (self.confirmation('other-server', serverName='other'),
                        self.confirmation('other-message', message='Allow browser_navigate?'),
                        self.confirmation('other-meta', _meta={'tool': 'navigate'}),
                        self.confirmation('with-input', requestedSchema={'type': 'object', 'properties': {'name': {'type': 'string'}}})):
            self.session._request(0, request)
            self.assertIn(request['id'], self.session._requests)
        self.session.reset()
        self.assertEqual(self.session._mcp_confirmations, set())
        self.session._server = Mock()
        self.session._request(self.session._generation, self.confirmation('new-conversation'))
        self.assertIn('new-conversation', self.session._requests)

    def test_send_failure_clears_grants_before_reconnection(self):
        server = self.session._server = Mock()
        self.session._thread_id = 'old-thread'
        self.session._request(0, self.confirmation())
        self.session.answer('confirm', {'action': 'accept', 'content': {}}, remember=True)
        self.assertTrue(self.session._mcp_confirmations)
        server.request.side_effect = RpcError('turn start failed')
        self.session._send(0, 'test')
        self.assertIsNone(self.session._server)
        self.assertIsNone(self.session._thread_id)
        self.assertFalse(self.session._mcp_confirmations)
        replacement = self.session._server = Mock()
        self.session._thread_id = 'new-thread'
        self.session._request(self.session._generation, self.confirmation('after-reconnect'))
        replacement.respond.assert_not_called()
        self.assertIn('after-reconnect', self.session._requests)

    def test_once_decline_and_failed_reply_never_add_mcp_grants(self):
        server = self.session._server = Mock()
        for result, remember in (({'action': 'accept', 'content': {}}, False),
                                 ({'action': 'decline', 'content': None}, True),
                                 ({'action': 'cancel', 'content': None}, True)):
            self.session._request(0, self.confirmation())
            self.session.answer('confirm', result, remember=remember)
            self.assertFalse(self.session._mcp_confirmations)
        self.session._request(0, self.confirmation())
        server.respond.side_effect = OSError('write failed')
        with self.assertRaises(OSError):
            self.session.answer('confirm', {'action': 'accept', 'content': {}}, remember=True)
        self.assertFalse(self.session._mcp_confirmations)
        self.assertIn('confirm', self.session._requests)

    def test_mcp_elicitation_waits_for_explicit_user_answer_even_with_auto_review(self):
        self.catalogue()
        self.session.set_approval_reviewer('auto_review')
        self.session.send('mcp-form', model='fake-fast', effort='low')
        self.wait(lambda: any(k == 'request' and d['method'] == 'mcpServer/elicitation/request' for k, d in self.events))
        request = next(d for k, d in self.events if k == 'request')
        self.assertEqual(request['params']['serverName'], 'browser-test')
        self.assertIn('mcp-1', self.session._requests)
        self.assertTrue(self.session.busy)
        self.assertTrue(self.session.answer('mcp-1', {'action': 'accept', 'content': {'allow': True}}))
        self.finished()
        text = next(d['text'] for k, d in self.events if k == 'assistant')
        self.assertEqual(json.loads(text)['result'], {'action': 'accept', 'content': {'allow': True}})

    def test_mcp_url_request_can_be_declined(self):
        self.catalogue()
        self.session.send('mcp-url', model='fake-fast', effort='low')
        self.wait(lambda: any(k == 'request' for k, _ in self.events))
        self.assertTrue(self.session.answer('mcp-1', {'action': 'decline', 'content': None}))
        self.finished()
        text = next(d['text'] for k, d in self.events if k == 'assistant')
        self.assertEqual(json.loads(text)['result'], {'action': 'decline', 'content': None})

    def setUp(self):
        self.events = []
        self.changed = threading.Condition()
        def emit(kind, data):
            with self.changed:
                self.events.append((kind, data))
                self.changed.notify_all()
        self.session = Session(emit, command=[sys.executable, str(ROOT / "tests/fake_server.py")])

    def tearDown(self):
        self.session.close()

    def wait(self, predicate):
        deadline = time.monotonic() + 5
        with self.changed:
            while not predicate():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self.fail(f"Timed out; events: {self.events}")
                self.changed.wait(remaining)

    def finished(self):
        self.wait(lambda: any(k == "state" and not d["busy"] for k, d in self.events))

    def catalogue(self):
        self.session.load_models()
        self.wait(lambda: any(k == "models_state" and not d["loading"] for k, d in self.events))
        return next(d["models"] for k, d in self.events if k == "models")

    def test_missing_codex_requests_setup_without_login_or_download(self):
        self.session.command = None
        with patch.object(self.session, 'resolve_codex', side_effect=CodexMissing('missing')):
            self.session.load_models()
            self.wait(lambda: any(k == 'models_state' and not d['loading'] for k, d in self.events))
        error = next(d for k, d in self.events if k == 'models_error')
        self.assertTrue(error['setup_required'])
        self.assertFalse(error['login_required'])

    def test_summary_uses_separate_ephemeral_thread_and_preserves_conversation(self):
        self.catalogue()
        self.session.send("元の依頼", model="fake-fast", effort="low")
        self.finished()
        server, thread = self.session._server, self.session.thread_id
        self.events.clear()
        self.session.approvals_reviewer = "auto_review"
        self.session.summarize("あなた\n元の依頼\nCodex\n回答", model="fake-fast", effort="low")
        self.finished()
        result = next(d["text"] for k, d in self.events if k == "summary")
        self.assertTrue(result.startswith("以下は前の会話からの引き継ぎです。"))
        params = json.loads(result[result.index('{'):])
        self.assertTrue(params["ephemeral"])
        self.assertEqual(params["approvalsReviewer"], "user")
        self.assertEqual(params["sandbox"], "read-only")
        self.assertEqual(params["model"], "fake-fast")
        self.assertEqual(params["config"]["model_reasoning_effort"], "low")
        self.assertIn("ツールは使わず", params["developerInstructions"])
        self.assertIs(self.session._server, server)
        self.assertEqual(self.session.thread_id, thread)
        self.assertFalse(any(k in {"user", "assistant", "delta"} for k, _ in self.events))

    def test_connection_identity_is_shared_by_catalogue_conversation_and_summary(self):
        info = {"name": "example", "title": "Example", "version": "1"}
        self.session.client_info = info
        with patch.object(SharedSession, '_initialize', wraps=SharedSession._initialize) as handshake:
            self.catalogue()
            self.session.send("依頼", model="fake-fast", effort="low")
            self.finished()
            self.events.clear()
            self.session.summarize("会話", model="fake-fast", effort="low")
            self.finished()
        self.assertEqual(handshake.call_count, 3)
        for call in handshake.call_args_list:
            self.assertEqual(call.kwargs['client_info'], info)

    def test_product_summary_instructions_reach_separate_thread(self):
        self.catalogue()
        instructions = "会話の引き継ぎ用要約だけを生成。製品固有の要約条件。"
        self.session.summary_instructions = instructions
        self.session.summarize("会話", model="fake-fast", effort="low")
        self.finished()
        result = next(d["text"] for k, d in self.events if k == "summary")
        params = json.loads(result[result.index('{'):])
        self.assertEqual(params["developerInstructions"], instructions)
        self.assertTrue(params["ephemeral"])
        self.assertEqual(params["sandbox"], "read-only")

    def test_failed_summary_does_not_emit_copy(self):
        self.session.command.append("--fail-summary")
        self.session.summarize("会話")
        self.finished()
        self.assertFalse(any(k == "summary" for k, _ in self.events))
        self.assertFalse(self.session.busy)

    def test_summary_rejects_operation_requests(self):
        self.session.command.append("--summary-request")
        self.session.summarize("会話")
        self.finished()
        self.assertFalse(any(k in {"summary", "request"} for k, _ in self.events))
        self.assertIn("操作要求を拒否", self.events[-1][1]["message"])

    def test_summary_can_be_interrupted(self):
        self.session.command.append("--wait-summary")
        self.session.summarize("会話")
        self.wait(lambda: self.session._summary is not None and self.session._summary._turn_id is not None)
        with self.assertRaises(RpcError):
            self.session.send("次の依頼")
        self.session.interrupt()
        self.finished()
        self.assertFalse(any(k == "summary" for k, _ in self.events))

    def test_closing_session_stops_summary_server(self):
        self.session.command.append("--wait-summary")
        self.session.summarize("会話")
        self.wait(lambda: self.session._summary is not None and self.session._summary._turn_id is not None)
        server = self.session._summary._server
        self.session.close()
        self.assertIsNotNone(server._process.poll())
        self.assertFalse(any(k == "summary" for k, _ in self.events))

    def settings(self):
        return json.loads(next(d["text"] for k, d in self.events if k == "assistant"))

    def test_catalogue_pagination_and_supported_efforts(self):
        models = self.catalogue()
        self.assertEqual([entry["model"] for entry in models], ["fake-fast", "fake-steady", "fake-no-effort"])
        self.assertEqual(models[0]["supportedReasoningEfforts"][-1]["reasoningEffort"], "future-effort")
        self.assertIsNone(self.session.thread_id)
        defaults = next(d for k, d in self.events if k == "models")
        self.assertEqual(defaults["default_model"], "fake-fast")
        self.assertEqual(defaults["default_effort"], "low")
        self.assertNotEqual(defaults["default_effort"], models[0]["defaultReasoningEffort"])

    def test_signed_out_catalogue_requests_login(self):
        self.session.command.append("--signed-out")
        self.session.load_models()
        self.wait(lambda: any(k == "models_state" and not d["loading"] for k, d in self.events))
        error = next(d for k, d in self.events if k == "models_error")
        self.assertTrue(error["login_required"])
        self.assertIn("ChatGPTにログイン", error["message"])
        self.assertFalse(any(k == "models" for k, _ in self.events))

    def test_provider_without_openai_auth_can_load_models(self):
        self.session.command.append("--no-auth-needed")
        self.assertTrue(self.catalogue())
        self.assertFalse(any(k == "models_error" for k, _ in self.events))

    def test_current_hidden_model_is_visible(self):
        self.session.command.append("--default-hidden")
        models = self.catalogue()
        self.assertIn("fake-hidden", [entry["model"] for entry in models])
        defaults = next(d for k, d in self.events if k == "models")
        self.assertEqual(defaults["default_model"], "fake-hidden")

    def test_current_unlisted_model_is_not_replaced(self):
        self.session.command.append("--default-unlisted")
        models = self.catalogue()
        self.assertEqual(models[0]["model"], "fake-unlisted")
        self.assertEqual(models[0]["supportedReasoningEfforts"][0]["reasoningEffort"], "low")

    def test_selected_model_and_effort_reach_server_and_continue(self):
        self.catalogue()
        self.events.clear()
        self.session.send("settings", model="fake-fast", effort="future-effort")
        self.finished()
        settings = self.settings()
        self.assertEqual(settings["thread"]["model"], "fake-fast")
        self.assertEqual(settings["thread"]["config"], {"model_reasoning_effort": "future-effort"})
        self.assertEqual(settings["turn"]["model"], "fake-fast")
        self.assertEqual(settings["turn"]["effort"], "future-effort")
        thread = next(d for k, d in self.events if k == "thread")
        self.assertEqual(thread["reasoning_effort"], "future-effort")
        self.events.clear()
        self.session.send("settings", model="fake-fast", effort="future-effort")
        self.finished()
        self.assertEqual(self.settings()["turn"]["effort"], "future-effort")
        self.events.clear()
        original_thread = self.session.thread_id
        self.session.send("settings", model="fake-steady", effort="medium")
        self.finished()
        self.assertEqual(self.session.thread_id, original_thread)
        self.assertEqual(self.settings()["turn"]["model"], "fake-steady")
        self.assertEqual(self.settings()["turn"]["effort"], "medium")
        self.events.clear()
        self.session.send("settings", model="fake-no-effort")
        self.finished()
        self.assertIsNone(self.settings()["turn"]["effort"])
        self.session.reset()
        self.events.clear()
        self.session.send("settings", model="fake-steady", effort="medium")
        self.finished()
        self.assertEqual(self.settings()["thread"]["model"], "fake-steady")

    def test_reviewer_is_tab_local_and_can_change_between_turns(self):
        self.session.set_approval_reviewer("auto_review")
        self.session.send("settings")
        self.finished()
        settings = self.settings()
        self.assertEqual(settings["thread"]["approvalsReviewer"], "auto_review")
        self.assertEqual(settings["turn"]["approvalsReviewer"], "auto_review")
        thread_id = self.session.thread_id
        self.events.clear()
        self.session.set_approval_reviewer("user")
        self.session.send("settings")
        self.finished()
        self.assertEqual(self.session.thread_id, thread_id)
        self.assertEqual(self.settings()["turn"]["approvalsReviewer"], "user")
        with self.assertRaises(RpcError):
            self.session.set_approval_reviewer("never")

    def test_session_scoped_requested_permissions(self):
        self.session.send("permissions")
        self.wait(lambda: "permissions-1" in self.session._requests)
        grant = {"permissions": {"fileSystem": {"write": ["/tmp/test-output.pdf"]}}, "scope": "session"}
        self.session.answer("permissions-1", grant)
        self.finished()
        response = next(d for k, d in self.events if k == "assistant")
        import json
        self.assertEqual(json.loads(response["text"])["result"], grant)

    def test_default_does_not_override_config(self):
        self.session.send("settings")
        self.finished()
        settings = self.settings()
        self.assertNotIn("model", settings["thread"])
        self.assertNotIn("config", settings["thread"])
        self.assertNotIn("model", settings["turn"])
        self.assertIsNone(settings["turn"]["effort"])

    def test_model_without_reasoning_options(self):
        self.catalogue()
        self.events.clear()
        self.session.send("settings", model="fake-no-effort")
        self.finished()
        self.assertIsNone(self.settings()["turn"]["effort"])

    def test_invalid_model_and_effort_are_rejected_before_send(self):
        with self.assertRaises(RpcError):
            self.session.send("test", model="unavailable")
        self.catalogue()
        for model, effort in [("picker-fake-fast", "low"), ("fake-fast", "medium"),
                              (None, "low"), ("fake-hidden", "low"), ("fake-image", "low")]:
            with self.subTest(model=model, effort=effort), self.assertRaises(RpcError):
                self.session.send("test", model=model, effort=effort)
        self.assertFalse(self.session.busy)
        self.assertIsNone(self.session.thread_id)

    def test_catalogue_failure_and_retry(self):
        self.session.command.append("--fail-models")
        self.session.load_models()
        self.wait(lambda: any(k == "models_state" and not d["loading"] for k, d in self.events))
        self.assertTrue(any(k == "models_error" for k, _ in self.events))
        self.assertFalse(self.session.busy)
        self.session.command.pop()
        self.events.clear()
        self.assertEqual(len(self.catalogue()), 3)

    def test_catalogue_cursor_cycle_is_an_error(self):
        self.session.command.append("--cycle-models")
        self.session.load_models()
        self.wait(lambda: any(k == "models_state" and not d["loading"] for k, d in self.events))
        self.assertTrue(any(k == "models_error" and "繰り返" in d["message"] for k, d in self.events))

    def test_reset_does_not_drop_queued_catalogue_updates(self):
        queued = []
        self.session.dispatch = queued.append
        self.session._emit("models_state", loading=True)
        self.session._emit("models", models=[])
        self.session._emit("models_state", loading=False)
        self.session._emit("delta", item_id="stale", text="old conversation")
        self.session.reset()
        for callback in queued:
            callback()
        self.assertEqual([k for k, _ in self.events], ["models_state", "models", "models_state", "reset"])

    def test_continue_and_reset(self):
        self.session.send("first")
        self.finished()
        thread = self.session.thread_id
        self.events.clear()
        self.session.send("second")
        self.finished()
        self.assertEqual(thread, self.session.thread_id)
        self.assertFalse(any(k == "thread" for k, _ in self.events))
        self.assertTrue(any(k == "assistant" and d["text"] == "second" for k, d in self.events))
        self.session.reset()
        self.assertIsNone(self.session.thread_id)

    def test_approval_and_question(self):
        for prompt, request_id, result in [
            ("approval", "approval-1", {"decision": "decline"}),
            ("question", "question-1", {"answers": {"name": {"answers": ["test"]}}}),
        ]:
            self.events.clear()
            self.session.send(prompt)
            self.wait(lambda: any(k == "request" for k, _ in self.events))
            self.assertTrue(self.session.answer(request_id, result))
            self.assertFalse(self.session.answer(request_id, result))
            self.finished()

    def test_paths_in_prompt_and_turn_scoped_permission_grants(self):
        self.session.send("settings")
        self.finished()
        settings = self.settings()
        self.assertEqual(settings["thread"]["sandbox"], "read-only")
        self.assertEqual(settings["turn"]["sandboxPolicy"], {"type": "readOnly", "networkAccess": False})
        for permission in ({"fileSystem": {"write": ["/tmp/test-output.pdf"]}}, {}):
            self.events.clear()
            self.session.send("permissions")
            self.wait(lambda: any(k == "request" for k, _ in self.events))
            self.session.answer("permissions-1", {"permissions": permission, "scope": "turn"})
            self.finished()
            response = json.loads(next(d["text"] for k, d in self.events if k == "assistant"))
            self.assertEqual(response["result"], {"permissions": permission, "scope": "turn"})

    def test_interrupt_and_busy_guard(self):
        self.session.send("wait")
        self.wait(lambda: self.session._turn_id is not None)
        with self.assertRaises(RpcError):
            self.session.send("another")
        with self.assertRaises(RpcError):
            self.session.reset()
        self.session.interrupt()
        self.finished()
        self.assertFalse(self.session.busy)

    def test_paths_do_not_automatically_change_sandbox(self):
        self.session.send("settings")
        self.finished()
        self.assertEqual(self.settings()["turn"]["sandboxPolicy"]["type"], "readOnly")
        self.events.clear()
        self.session.send("/tmp/output.pdf を作成して")
        self.finished()
        self.assertEqual(self.session._server.cwd, self.session._scratch)

    def test_unknown_request_is_rejected(self):
        self.session.send("unknown")
        self.finished()
        self.assertTrue(any(k == "error" and "unknown/request" in d["message"] for k, d in self.events))
        self.assertTrue(any(k == "assistant" and "-32601" in d["text"] for k, d in self.events))

    def test_disconnect_and_reconnect(self):
        self.session.send("exit")
        self.finished()
        self.session.reset()
        self.events.clear()
        self.session.send("reconnected")
        self.finished()
        self.assertTrue(any(k == "assistant" for k, _ in self.events))

    def test_no_shell_or_persistent_approval_override(self):
        command = server_command("/bin/codex")
        self.assertEqual(command[:3], ["/bin/codex", "app-server", "--stdio"])
        self.assertIn('approvals_reviewer="user"', command)
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", command)

if __name__ == "__main__":
    unittest.main()
