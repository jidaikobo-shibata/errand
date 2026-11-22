"""Product-independent Codex conversation controller with read-only defaults."""

from concurrent.futures import ThreadPoolExecutor
import logging
import shutil
import tempfile
import threading
import time

from .protocol import AppServer, CodexMissing, RpcError, server_command
from .connection import initialize


class LoginRequired(RpcError):
    pass


LOGIN_GUIDANCE = "ChatGPTにログインして使い始めてください。「ChatGPTにログイン」を押すとブラウザが開きます。"


STOP_FAILED = "前のCodex CLIの停止を確認できませんでした。このタブを閉じてください。"


INTERRUPT_TIMEOUT_SECONDS = 10


class Session:
    """All callbacks are delivered through dispatch, usually GLib.idle_add."""

    def __init__(self, emit, dispatch=lambda fn: fn(), codex=None, command=None, *, instructions,
                 summary_instructions, client_info, resolve_codex=None, scratch_prefix="chat-"):
        self.emit = emit
        self.dispatch = dispatch
        self.codex = codex
        self.command = command
        self.instructions = instructions
        self.summary_instructions = summary_instructions
        self.client_info = dict(client_info)
        self.resolve_codex = resolve_codex
        self.scratch_prefix = scratch_prefix
        self._summary = None
        self._summary_result_token = None
        self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="errand")
        self._lock = threading.RLock()
        self._stop_changed = threading.Condition(self._lock)
        self._stopping_servers = set()
        self._failed_servers = set()
        self._generation = 0
        self._conversation_generation = 0
        self._closed = False
        self._server = None
        self._thread_id = None
        self._turn_id = None
        self._starting_turn = False
        self._early_completions = {}
        self._early_requests = {}
        self._early_updates = []
        self._submission_id = 0
        self._busy = False
        self._interrupt_requested = False
        self._interrupt_target = None
        self._interrupt_timer = None
        self._model = None
        self._effort = None
        self.approvals_reviewer = "user"
        self._models = []
        self._loading_models = False
        self._catalogue_server = None
        self._requests = {}
        self._answering_requests = set()
        self._mcp_confirmations = set()
        self._items = {}
        self._scratch = tempfile.mkdtemp(prefix=scratch_prefix)

    @property
    def busy(self):
        return self._busy

    @property
    def thread_id(self):
        return self._thread_id

    def _emit(self, kind, *, conversation_scoped=False, **data):
        generation = self._generation
        if kind in {"delta", "assistant"}:
            data["received_at"] = time.monotonic()
        elif kind == "state" and not data["busy"] and not data.get("idle_disconnect"):
            data["finished_at"] = time.monotonic()
        conversation_generation = self._conversation_generation
        transcript_event = conversation_scoped or kind in {"user", "submitted", "delta", "assistant"}

        summary_token = self._summary_result_token if kind == "summary" else None

        def deliver():
            current = kind.startswith("models") or generation == self._generation
            if transcript_event:
                current = conversation_generation == self._conversation_generation
            elif summary_token is not None:
                current = summary_token is self._summary_result_token
            if not self._closed and current:
                self.emit(kind, data)
            return False

        self.dispatch(deliver)

    def load_models(self):
        with self._lock:
            if self._closed or self._loading_models:
                return False
            if self._failed_servers:
                self._emit("models_error", message=STOP_FAILED)
                return False
            self._loading_models = True
        self._emit("models_state", loading=True)
        self._pool.submit(self._load_models)
        return True

    def _load_models(self):
        server = None
        initialized = False
        try:
            self._wait_for_server_stops()
            command = self._server_command()
            server = AppServer(command, self._scratch, lambda _: None,
                               lambda message: server.reject(message["id"]), lambda _: None)
            with self._lock:
                if self._closed:
                    return
                self._catalogue_server = server
            server.start()
            self._initialize(server, client_info=self.client_info)
            initialized = True
            account = server.request("account/read", {"refreshToken": False}).result(timeout=30)
            if account.get("requiresOpenaiAuth") is True and account.get("account") is None:
                raise LoginRequired(LOGIN_GUIDANCE)
            # Resolve Codex's actual defaults, including profiles/new-thread rules,
            # without sending a prompt or creating a persistent conversation.
            defaults = server.request("thread/start", {
                "cwd": self._scratch, "sandbox": "read-only",
                "approvalPolicy": "on-request", "approvalsReviewer": "user",
                "ephemeral": True,
            }).result(timeout=60)
            default_model = defaults["model"]
            default_effort = defaults.get("reasoningEffort")
            models, seen = [], set()
            cursor = None
            while not self._closed:
                params = {"limit": 100, "includeHidden": True}
                if cursor:
                    params["cursor"] = cursor
                result = server.request("model/list", params).result(timeout=30)
                for model in result["data"]:
                    if ((not model.get("hidden", False) or model.get("model") == default_model) and model.get("model")
                            and "text" in model.get("inputModalities", ["text", "image"])):
                        if not any(entry["model"] == model["model"] for entry in models):
                            models.append(model)
                cursor = result.get("nextCursor")
                if not cursor:
                    break
                if cursor in seen:
                    raise RpcError("モデル一覧のページ取得が繰り返されました。")
                seen.add(cursor)
            if not self._closed:
                if not any(entry["model"] == default_model for entry in models):
                    models.insert(0, {
                        "id": default_model, "model": default_model, "displayName": default_model,
                        "description": "現在のCodex設定で選ばれているモデルです。",
                        "defaultReasoningEffort": default_effort,
                        "supportedReasoningEfforts": ([{"reasoningEffort": default_effort,
                                                       "description": "現在のCodex設定の推論の強さです。"}]
                                                     if default_effort is not None else []),
                    })
                current = next(entry for entry in models if entry["model"] == default_model)
                options = current.setdefault("supportedReasoningEfforts", [])
                if default_effort is not None and not any(option["reasoningEffort"] == default_effort for option in options):
                    options.append({"reasoningEffort": default_effort,
                                    "description": "現在のCodex設定の推論の強さです。"})
                self._models = models
                self._emit("models", models=models, default_model=default_model, default_effort=default_effort)
        except Exception as error:
            if not self._closed:
                self._emit("models_error", message=str(error), login_required=isinstance(error, LoginRequired),
                           setup_required=isinstance(error, CodexMissing) or not initialized)
        finally:
            with self._lock:
                owned = server is not None and self._catalogue_server is server
                if owned:
                    self._catalogue_server = None
                    self._stopping_servers.add(server)
            if owned and not self._stop_server(server):
                self._emit("models_error", message=STOP_FAILED)
            self._loading_models = False
            self._emit("models_state", loading=False)

    @staticmethod
    def _initialize(server, timeout=30, cancel=None, *, client_info):
        initialize(server, client_info, timeout=timeout, cancel=cancel)

    def _server_command(self):
        if self.command:
            return self.command
        if self.resolve_codex is None:
            raise RpcError("Codexの実行ファイル探索処理が設定されていません。")
        return server_command(self.resolve_codex(self.codex))

    def send(self, text, model=None, effort=None):
        text = text.strip()
        if not text:
            raise RpcError("お願いを入力してください。")
        if model is not None and (not isinstance(model, str) or not model.strip()):
            raise RpcError("有効なモデルを選んでください。")
        if model:
            entry = next((entry for entry in self._models if entry["model"] == model), None)
            if entry is None:
                raise RpcError("モデル一覧を取得して、利用可能なモデルを選んでください。")
            supported = {option["reasoningEffort"] for option in entry.get("supportedReasoningEfforts", [])}
            if effort is not None and effort not in supported:
                raise RpcError("選択したモデルは、その推論の強さに対応していません。")
        elif effort is not None:
            raise RpcError("推論の強さを指定する場合はモデルを選んでください。")
        with self._lock:
            if self._closed:
                raise RpcError("この会話は終了しています。")
            if self._busy:
                raise RpcError("実行中です。完了を待つか、中断してください。")
            if self._failed_servers:
                raise RpcError(STOP_FAILED)
            self._submission_id += 1
            self._summary_result_token = None
            self._items.clear()
            self._model, self._effort = model, effort
            self._busy = True
            self._interrupt_requested = False
            self._interrupt_target = None
            generation, submission_id = self._generation, self._submission_id
            self._emit("user", text=text, started_at=time.monotonic())
            self._emit("state", busy=True, message="Codexに接続しています…")
            if self._current(generation):
                self._pool.submit(self._send, generation, text, submission_id)

    def set_approval_reviewer(self, reviewer):
        if self._busy:
            raise RpcError("承認方法は応答を待ってから変更してください。")
        if reviewer not in {"user", "auto_review"}:
            raise RpcError("未対応の承認方法です。")
        self.approvals_reviewer = reviewer

    def _current(self, generation):
        return not self._closed and generation == self._generation

    def _send(self, generation, text, submission_id=None):
        submission_id = self._submission_id if submission_id is None else submission_id
        try:
            if not self._server:
                self._wait_for_server_stops()
                command = self._server_command()
                cwd = self._scratch
                server = AppServer(
                    command, cwd,
                    lambda m: self._event(generation, m),
                    lambda m: self._request(generation, m),
                    lambda error: self._disconnected(generation, error),
                )
                with self._lock:
                    if not self._current(generation):
                        return
                    if self._interrupt_requested:
                        self._finish_turn({"status": "interrupted"})
                        return
                    self._server = server
                server.start()
                self._initialize(server, client_info=self.client_info)
                params = {
                    "cwd": cwd,
                    "sandbox": "read-only",
                    "approvalPolicy": "on-request",
                    "approvalsReviewer": self.approvals_reviewer,
                    "developerInstructions": self.instructions,
                    "ephemeral": True,
                }
                if self._model is not None:
                    params["model"] = self._model
                if self._effort is not None:
                    params["config"] = {"model_reasoning_effort": self._effort}
                result = server.request("thread/start", params).result(timeout=60)
                with self._lock:
                    if not self._current(generation):
                        return
                    self._thread_id = result["thread"]["id"]
                    self._emit("thread", thread_id=self._thread_id, model=result.get("model", ""),
                               reasoning_effort=result.get("reasoningEffort"))
            if not self._current(generation):
                return
            # Explicit turn policy prevents inherited extra writable roots/network settings.
            sandbox = {"type": "readOnly", "networkAccess": False}
            params = {
                "threadId": self._thread_id,
                "input": [{"type": "text", "text": text}],
                "approvalPolicy": "on-request", "approvalsReviewer": self.approvals_reviewer,
                "sandboxPolicy": sandbox,
            }
            if self._model is not None:
                params["model"] = self._model
            # Explicit null clears a reasoning setting when switching to a
            # model without supported reasoning options on the same thread.
            params["effort"] = self._effort
            with self._lock:
                if not self._current(generation):
                    return
                if self._interrupt_requested:
                    self._finish_turn({"status": "interrupted"})
                    return
                self._starting_turn = True
                server = self._server
            result = server.request("turn/start", params).result(timeout=60)
            if not self._current(generation):
                return
            with self._lock:
                if not self._current(generation) or submission_id != self._submission_id:
                    return
                turn = result.get("turn")
                turn_id = turn.get("id") if isinstance(turn, dict) else None
                if not isinstance(turn_id, str) or not turn_id:
                    raise RpcError("Codexの送信応答に有効な依頼IDがありません。")
                self._starting_turn = False
                completion = self._early_completions.get(turn_id)
                self._early_completions.clear()
                early_requests = [message for owner, message in self._early_requests.values()
                                  if owner == submission_id]
                self._turn_id = turn_id
                self._emit("submitted", text=text)
                updates, self._early_updates = self._early_updates, []
                for update in updates:
                    self._event(generation, update)
                if completion is not None or turn.get("status") in {"completed", "failed", "interrupted"}:
                    self._finish_turn(completion if completion is not None else turn)
                elif self._busy:
                    self._emit("state", busy=True, message="実行中…")
                if self._busy and self._interrupt_requested:
                    self._background_cleanup(lambda: self._interrupt(generation, submission_id))
            for request in early_requests:
                self._request(generation, request, replay_submission=submission_id)
        except Exception as error:
            with self._lock:
                if not self._current(generation):
                    return
                if submission_id != self._submission_id:
                    for request_id, (owner, _) in tuple(self._early_requests.items()):
                        if owner == submission_id:
                            self._early_requests.pop(request_id)
                    return
                self._cancel_interrupt_deadline()
                failed, self._server = self._server, None
                if failed:
                    self._stopping_servers.add(failed)
                self._thread_id = self._turn_id = None
                self._starting_turn = False
                self._early_completions.clear()
                self._early_requests.clear()
                self._early_updates.clear()
                self._requests.clear()
                self._items.clear()
                self._mcp_confirmations.clear()
                self._generation += 1
            if failed:
                self._stop_server(failed)
            with self._lock:
                self._busy = False
                blocked = bool(self._failed_servers)
                self._emit("requests_clear")
                self._emit("error", message=STOP_FAILED if blocked else str(error))
                self._emit("state", busy=False, status="failed", message=(
                    STOP_FAILED if blocked else "接続を破棄しました。次の送信で新しい会話として再接続します。"))

    def _event(self, generation, message):
        with self._lock:
            if not self._current(generation):
                return
            method, params = message.get("method"), message.get("params", {})
            if params.get("threadId") and self._thread_id and params["threadId"] != self._thread_id:
                return
            turn_id = params.get("turnId")
            if turn_id is not None and method in {
                "item/agentMessage/delta", "item/started", "item/completed", "item/commandExecution/outputDelta", "error",
            }:
                if self._starting_turn:
                    self._early_updates.append(message)
                    return
                if not self._busy or turn_id != self._turn_id:
                    return
            if method == "item/agentMessage/delta":
                self._emit("delta", item_id=params["itemId"], text=params.get("delta", ""))
            elif method in {"item/started", "item/completed"}:
                item = params.get("item", {})
                item_id = item.get("id", "")
                self._items[item_id] = item
                if item.get("type") == "agentMessage" and method == "item/completed":
                    self._emit("assistant", item_id=item_id, text=item.get("text", ""))
                elif item.get("type") in {"commandExecution", "fileChange", "mcpToolCall", "webSearch"}:
                    self._emit("progress", item=item, completed=method == "item/completed")
            elif method == "item/commandExecution/outputDelta":
                self._emit("output", item_id=params.get("itemId", ""), text=params.get("delta", ""))
            elif method == "turn/completed":
                turn = params.get("turn", {})
                turn_id = turn.get("id")
                if self._starting_turn and turn_id:
                    self._early_completions[turn_id] = turn
                elif self._busy and self._turn_id and turn_id == self._turn_id:
                    self._finish_turn(turn)
            elif method == "serverRequest/resolved":
                request_id = params.get("requestId")
                self._early_requests.pop(request_id, None)
                self._requests.pop(request_id, None)
                self._emit("request_resolved", request_id=request_id)
            elif method == "error":
                error = params.get("error", {})
                self._emit("error", message=error.get("message", str(error)))

    def _finish_turn(self, turn):
        self._cancel_interrupt_deadline()
        self._busy = False
        self._turn_id = None
        self._requests.clear()
        self._emit("requests_clear")
        status = turn.get("status", "completed")
        messages = {"completed": "入力を待っています。", "interrupted": "中断しました。", "failed": "作業に失敗しました。"}
        if turn.get("error"):
            self._emit("error", message=turn["error"].get("message", str(turn["error"])))
        self._emit("state", conversation_scoped=True, busy=False, message=messages.get(status, status), status=status)

    def _request(self, generation, message, *, replay_submission=None):
        from ..core.elicitation import confirmation_key

        method, request_id = message["method"], message["id"]
        supported = {
            "item/commandExecution/requestApproval", "item/fileChange/requestApproval",
            "item/tool/requestUserInput", "item/permissions/requestApproval",
            "mcpServer/elicitation/request",
        }
        with self._lock:
            server = self._server
            if not self._current(generation) or server is None:
                return
            if replay_submission is not None:
                pending = self._early_requests.get(request_id)
                if pending is None or pending[0] != replay_submission or pending[1] is not message:
                    return
                self._early_requests.pop(request_id)
            params = dict(message.get("params") or {})
            thread_id, turn_id = params.get("threadId"), params.get("turnId")
            wrong_thread = thread_id is not None and thread_id != self._thread_id
            if (replay_submission is None and method in supported and not wrong_thread
                    and turn_id is not None and self._starting_turn):
                self._early_requests[request_id] = (self._submission_id, message)
                return
            old_submission = replay_submission is not None and replay_submission != self._submission_id
            wrong_turn = old_submission or (turn_id is not None and (not self._busy or turn_id != self._turn_id))
            if method in supported and not (wrong_thread or wrong_turn):
                key = confirmation_key(params) if method == "mcpServer/elicitation/request" else None
                if key is None or key not in self._mcp_confirmations:
                    self._requests[request_id] = message
                    params["item"] = self._items.get(params.get("itemId"), {})
                    self._emit("request", request_id=request_id, method=method, params=params)
                    return
                accepted = True
            else:
                accepted = False

        if accepted:
            server.respond(request_id, {'action': 'accept', 'content': {}})
        else:
            server.reject(request_id)
            with self._lock:
                if self._current(generation) and method not in supported:
                    self._emit("error", message=f"未対応の要求を拒否しました: {method}")

    def answer(self, request_id, result, remember=False):
        return self._submit_answer(request_id, result, remember, background=False)

    def answer_in_background(self, request_id, result, remember=False):
        return self._submit_answer(request_id, result, remember, background=True)

    def _submit_answer(self, request_id, result, remember, *, background):
        from ..core.elicitation import confirmation_key

        with self._lock:
            message = self._requests.get(request_id)
            server = self._server
            token = (self._generation, request_id)
            if self._closed or message is None or server is None or token in self._answering_requests:
                return False
            key = (confirmation_key(message.get('params', {})) if remember
                   and message['method'] == 'mcpServer/elicitation/request'
                   and result == {'action': 'accept', 'content': {}} else None)
            self._answering_requests.add(token)
            if background:
                self._pool.submit(self._write_answer, server, token, message, result, key, background=True)
                return True
        return self._write_answer(server, token, message, result, key, background=False)

    def _write_answer(self, server, token, message, result, key, *, background):
        generation, request_id = token
        try:
            with self._lock:
                if not self._current(generation) or self._requests.get(request_id) is not message:
                    return False
            server.respond(request_id, result)
            with self._lock:
                if not self._current(generation):
                    return False
                if key is not None:
                    self._mcp_confirmations.add(key)
                if self._requests.get(request_id) is message:
                    self._requests.pop(request_id)
                    self._emit("request_resolved", request_id=request_id)
            return True
        except Exception as error:
            if not background:
                raise
            with self._lock:
                if self._current(generation) and self._requests.get(request_id) is message:
                    self._emit("request_error", message=f"回答を送信できませんでした: {error}")
            return False
        finally:
            with self._lock:
                self._answering_requests.discard(token)

    def interrupt(self):
        with self._lock:
            summary = self._summary
            if summary is None:
                if self._closed or not self._busy:
                    return
                self._interrupt_requested = True
                generation, submission_id = self._generation, self._submission_id
                self._emit("state", busy=True, message="中断しています…")
                if self._current(generation):
                    self._background_cleanup(lambda: self._interrupt(generation, submission_id))
                return
        summary.interrupt()

    def _interrupt(self, generation, submission_id):
        try:
            with self._lock:
                if (not self._current(generation) or submission_id != self._submission_id
                        or not self._busy or not self._interrupt_requested or not self._server):
                    return
                server, thread_id, turn_id = self._server, self._thread_id, self._turn_id
                if thread_id is None:
                    stopped_generation = self._detach_interrupted_server(server)
                else:
                    if turn_id is None and not self._starting_turn:
                        return
                    target = (generation, submission_id, turn_id)
                    if self._interrupt_target == target:
                        return
                    self._interrupt_target = target
                    if self._interrupt_timer is None:
                        timer = threading.Timer(INTERRUPT_TIMEOUT_SECONDS, self._interrupt_deadline,
                                                args=(server, generation, submission_id))
                        timer.daemon = False
                        self._interrupt_timer = timer
                        timer.start()
            if thread_id is None:
                self._finish_interrupted_server(server, stopped_generation)
                return
            if turn_id is None:
                return
            # This write can block independently of the deadline.
            server.request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id}).result(
                timeout=INTERRUPT_TIMEOUT_SECONDS)
        except Exception as error:
            with self._lock:
                if (self._current(generation) and submission_id == self._submission_id
                        and self._busy and self._turn_id == turn_id):
                    self._emit("error", message=f"中断要求を送信できませんでした: {error}")

    def _cancel_interrupt_deadline(self):
        if self._interrupt_timer is not None:
            self._interrupt_timer.cancel()
            self._interrupt_timer = None
        self._interrupt_target = None

    def _interrupt_deadline(self, server, generation, submission_id):
        with self._lock:
            if (not self._current(generation) or self._submission_id != submission_id
                    or not self._busy or not self._interrupt_requested or self._server is not server):
                return
            stopped_generation = self._detach_interrupted_server(server)
        self._finish_interrupted_server(server, stopped_generation)

    def _detach_interrupted_server(self, server):
        self._cancel_interrupt_deadline()
        self._server = None
        self._thread_id = self._turn_id = None
        self._starting_turn = False
        self._early_completions.clear()
        self._early_requests.clear()
        self._early_updates.clear()
        self._mcp_confirmations.clear()
        self._stopping_servers.add(server)
        self._generation += 1
        return self._generation

    def _finish_interrupted_server(self, server, generation):
        stopped = self._stop_server(server)
        with self._lock:
            if self._current(generation):
                if not stopped:
                    self._emit("error", message=STOP_FAILED)
                self._finish_turn({"status": "interrupted" if stopped else "failed"})

    def _disconnected(self, generation, error):
        with self._lock:
            if not self._current(generation):
                return
            self._cancel_interrupt_deadline()
            old, self._server = self._server, None
            if old:
                self._stopping_servers.add(old)
                self._background_cleanup(lambda: self._stop_detached_server(old))
            was_busy = self._busy
            self._generation += 1
            self._busy = self._summary is not None
            self._starting_turn = False
            self._early_completions.clear()
            self._early_requests.clear()
            self._early_updates.clear()
            self._thread_id = self._turn_id = None
            self._requests.clear()
            self._items.clear()
            self._mcp_confirmations.clear()
            self._emit("requests_clear")
            self._emit("error", message=error, preserve_summary=True)
            if self._summary is not None:
                self._emit("state", busy=True, message="引き継ぎ用の要約を作成中…")
            else:
                self._emit("state", busy=False, idle_disconnect=not was_busy,
                           message="接続が終了しました。次の送信で新しい会話として再接続します。")

    def _wait_for_server_stops(self):
        with self._stop_changed:
            self._stop_changed.wait_for(lambda: self._closed or not self._stopping_servers)
            if self._closed:
                raise RpcError("この会話は終了しています。")
            if self._failed_servers:
                raise RpcError(STOP_FAILED)

    def _stop_server(self, server):
        stopped = False
        try:
            server.close()
            stopped = True
        except Exception:
            logging.getLogger(__name__).exception("Codex CLI shutdown failed")
        finally:
            with self._stop_changed:
                if stopped:
                    self._failed_servers.discard(server)
                else:
                    self._failed_servers.add(server)
                self._stopping_servers.discard(server)
                self._stop_changed.notify_all()
        return stopped

    def _stop_detached_server(self, server):
        if not self._stop_server(server):
            self._emit("error", message=STOP_FAILED, preserve_summary=True)

    @staticmethod
    def _background_cleanup(callback):
        # Independent of occupied communication workers; non-daemon so process
        # exit waits for cleanup even after the GTK application has quit.
        thread = threading.Thread(target=callback, name="errand-cleanup", daemon=False)
        thread.start()
        return thread

    def summarize(self, conversation, model=None, effort=None):
        if not conversation.strip():
            raise RpcError("要約する会話がありません。")
        answers, errors = {}, []

        def receive(kind, data):
            with self._lock:
                if self._closed or self._summary is not summary:
                    return
                if kind == "assistant":
                    answers[data["item_id"]] = data["text"]
                elif kind == "error":
                    errors.append(data["message"])
                elif kind == "request":
                    errors.append("要約中の操作要求を拒否しました。")
                    server = summary._server
                elif kind == "state" and not data["busy"]:
                    self._summary = None
                    self._busy = False
                    text = "\n\n".join(answers.values()).strip()
                    if data.get("status") == "completed" and text and not errors:
                        self._emit("summary", text="以下は前の会話からの引き継ぎです。\n\n" + text)
                        message = "要約しました。"
                    else:
                        message = "要約を作成できませんでした。" + (errors[-1] if errors else "中断または作成に失敗しました。")
                    self._emit("state", busy=False, message=message)

            if kind == "request" and server is not None:
                server.reject(data["request_id"])
            elif kind == "state" and not data["busy"]:
                summary.close(wait=False)

        with self._lock:
            if self._closed or self._busy:
                raise RpcError("応答を待ってから要約してください。")
            summary = Session(receive, codex=self.codex, command=self.command, instructions=self.summary_instructions,
                              summary_instructions=self.summary_instructions, client_info=self.client_info,
                              resolve_codex=self.resolve_codex, scratch_prefix=self.scratch_prefix)
            summary._models = self._models
            self._summary = summary
            self._summary_result_token = object()
            self._busy = True
            try:
                summary.send("次の会話を新しいCodexスレッドへ引き継ぐために要約してください。\n\n" + conversation,
                             model=model, effort=effort)
            except Exception as error:
                if not self._closed and self._summary is summary:
                    self._summary = None
                    self._busy = False
                    self._emit("state", busy=False, message=str(error))
                summary.close(wait=False)
                raise
            if self._summary is summary:
                self._emit("state", busy=True, message="引き継ぎ用の要約を作成中…")

    def reset(self):
        with self._lock:
            if self._closed:
                raise RpcError("この会話は終了しています。")
            if self._busy:
                raise RpcError("実行中のお願いを中断してから、新しいお願いを始めてください。")
            self._generation += 1
            self._conversation_generation += 1
            self._summary_result_token = None
            self._early_requests.clear()
            old, self._server = self._server, None
            if old:
                self._stopping_servers.add(old)
            self._thread_id = self._turn_id = None
            self._model = self._effort = None
            self._requests.clear()
            self._items.clear()
            self._mcp_confirmations.clear()
            if old:
                self._background_cleanup(lambda: self._stop_detached_server(old))
            self._emit("reset")

    def close(self, wait=True):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._cancel_interrupt_deadline()
            self._stop_changed.notify_all()
            self._mcp_confirmations.clear()
            self._generation += 1
            server, self._server = self._server, None
            catalogue, self._catalogue_server = self._catalogue_server, None
            summary, self._summary = self._summary, None
        def cleanup():
            if summary:
                try:
                    summary.close()
                except Exception:
                    logging.getLogger(__name__).exception("Codex summary shutdown failed")
            for process in (server, catalogue):
                if process:
                    self._stop_server(process)
            with self._stop_changed:
                self._stop_changed.wait_for(lambda: not self._stopping_servers)
                failed = tuple(self._failed_servers)
            for process in failed:
                self._stop_server(process)
            if self._failed_servers:
                logging.getLogger(__name__).error("Retaining Codex working directory %s", self._scratch)
                return
            shutil.rmtree(self._scratch)

        if wait:
            cleanup()
        else:
            self._background_cleanup(cleanup)
        self._pool.shutdown(wait=False, cancel_futures=True)
