"""ACP v1 conversation controller using the shared conversation events."""
from concurrent.futures import ThreadPoolExecutor
import logging
from pathlib import Path
import shutil
import tempfile
import threading
import time
import uuid

from ..core.process_rpc import JsonRpcProcess, RpcError


INTERRUPT_TIMEOUT_SECONDS = 5
STOP_FAILED = '前のCLIの停止を確認できませんでした。このタブを閉じてください。'


class Session:
    startup_message = 'お願いを入力してください。'
    supports_files = True
    supports_approvals = True
    supports_auto_review = False
    supports_reasoning = False
    supports_file_references = True

    def __init__(self, emit, *, dispatch=lambda fn: fn(), launch, instructions, summary_instructions,
                 assistant_name='AI', notice='', default_model=None, process_factory=JsonRpcProcess,
                 file_uri=None, required_mode=None, approval_modes=(), permission_policy=None, mode_notice_filter=None,
                 initial_approval_mode=None, save_approval_mode=None):
        self.emit, self.dispatch = emit, dispatch
        self.launch = launch
        self.instructions, self.summary_instructions = instructions, summary_instructions
        self.assistant_name, self.notice = assistant_name, notice
        self.default_model = default_model
        self.file_uri = file_uri or (lambda path: path.as_uri())
        self.required_mode = required_mode
        self.mode_notice_filter = mode_notice_filter
        self._changing_mode = None
        self.permission_policy = permission_policy
        self._attached_paths = ()
        self.approval_modes = tuple(approval_modes)
        self.approval_mode = initial_approval_mode or required_mode
        self.save_approval_mode = save_approval_mode
        self._active_mode = None
        self._available_modes = set()
        self.process_factory = process_factory
        self.codex = None  # Legacy controller/host compatibility.
        self.approvals_reviewer = 'user'
        self._lock = threading.RLock()
        self._connect_lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix='acp')
        # Only remove the working directory after the transport has stopped.
        self._scratch = tempfile.mkdtemp(prefix='chat-acp-')
        self._generation = 0
        self._conversation_generation = 0
        self._closed = self._busy = self._loading_models = False
        self._server = self._session_id = None
        self._initializing_disconnected = False
        self._models = []
        self._supports_model_selection = False
        self._requests = {}
        self._tools = {}
        self._text = ''
        self._item_id = None
        self._prompt_future = None
        self._interrupt_requested = False
        self._cancel_notice_turn = None
        self._stopping_turn = None
        self._connection_stop = None
        self._failed_server = None
        self._deferred_finish = None
        self._summary = None
        self._summary_result_token = None

    @property
    def busy(self):
        return self._busy

    def _current(self, generation):
        return not self._closed and generation == self._generation

    def _emit(self, kind, generation=None, *, conversation_scoped=False, **data):
        generation = self._generation if generation is None else generation

        if kind in {"delta", "assistant"}:
            data["received_at"] = time.monotonic()
        elif kind == "state" and not data["busy"] and not data.get("idle_disconnect"):
            data["finished_at"] = time.monotonic()
        conversation_generation = self._conversation_generation
        transcript_event = conversation_scoped or kind in {"user", "submitted", "delta", "assistant"}
        summary_token = self._summary_result_token if kind == "summary" else None

        def deliver():
            current = kind == "models" or generation == self._generation
            if transcript_event:
                current = conversation_generation == self._conversation_generation
            elif summary_token is not None:
                current = summary_token is self._summary_result_token
            if not self._closed and current:
                self.emit(kind, data)
            return False

        self.dispatch(deliver)

    def _connect(self, generation, *, for_turn=False):
        with self._connect_lock:
            while True:
                with self._lock:
                    if not self._current(generation):
                        raise RpcError('接続を終了しました。')
                    if for_turn and self._interrupt_requested:
                        raise RpcError('中断しました。')
                    if self._failed_server:
                        raise RpcError(STOP_FAILED)
                    if self._server and self._session_id:
                        return self._server
                    stopping = self._connection_stop
                    if stopping is None:
                        break
                stopping.wait()
            spec = self.launch(self._scratch, self.instructions)
            server = self.process_factory(
                spec['command'], spec['cwd'], lambda m: self._event(generation, server, m),
                lambda m: self._request(generation, server, m), lambda _: self._disconnected(generation, server),
                environment=spec['environment'], jsonrpc='2.0', label=self.assistant_name)
            with self._lock:
                if not self._current(generation):
                    raise RpcError('接続を終了しました。')
                if for_turn and self._interrupt_requested:
                    raise RpcError('中断しました。')
                self._server = server
                self._initializing_disconnected = False
            try:
                server.start()
                result = server.request('initialize', {
                    'protocolVersion': 1, 'clientCapabilities': {},
                    'clientInfo': spec.get('client_info', {'name': 'chat-foundation', 'version': '1'}),
                }).result(timeout=30)
                if result.get('protocolVersion') != 1:
                    raise RpcError('このACPバージョンには対応していません。')
                if spec.get('auth'):
                    method = spec['auth'].get('methodId')
                    if method not in {entry.get('id') for entry in result.get('authMethods', [])}:
                        raise RpcError('指定した認証方法に対応していません。')
                    server.request('authenticate', spec['auth']).result(timeout=30)
                result = server.request('session/new', {'cwd': spec['cwd'], 'mcpServers': []}).result(timeout=60)
                if not isinstance(result.get('sessionId'), str) or not result['sessionId']:
                    raise RpcError('会話を開始できませんでした。')
                mode = (result.get('modes') or {}).get('currentModeId')
                if self.required_mode and mode != self.required_mode:
                    # Start with the explicitly configured default, never an inherited grant.
                    self._set_mode(server, result['sessionId'], self.required_mode)
                self._active_mode = self.required_mode or mode
                self._available_modes = {m['id'] for m in (result.get('modes') or {}).get('availableModes', [])}
                models = result.get('models') or {}
                excluded = set(spec.get('excluded_models', ()))
                entries = []
                for entry in models.get('availableModels') or []:
                    model = entry.get('modelId')
                    if isinstance(model, str) and model and model not in excluded:
                        entries.append({'model': model, 'displayName': entry.get('name', model),
                                        'description': entry.get('description', ''), 'supportedReasoningEfforts': []})
                current = models.get('currentModelId') or self.default_model or 'default'
                if isinstance(current, str) and current not in excluded and not any(e['model'] == current for e in entries):
                    entries.insert(0, {'model': current, 'displayName': current, 'supportedReasoningEfforts': []})
                with self._lock:
                    if not self._current(generation) or self._server is not server or self._initializing_disconnected:
                        raise RpcError('接続を終了しました。')
                    self._session_id = result['sessionId']
                    self._models = entries
                    self._supports_model_selection = bool(models)
                    self.default_model = current
                return server
            except Exception:
                self._dispose_connection(expected_server=server)
                raise

    def _set_mode(self, server, session_id, mode):
        with self._lock:
            self._changing_mode = mode
        try:
            server.request('session/set_mode', {'sessionId': session_id, 'modeId': mode}).result(timeout=15)
        finally:
            with self._lock:
                self._changing_mode = None

    def load_models(self):
        with self._lock:
            if self._closed or self._loading_models:
                return False
            self._loading_models = True
            generation = self._generation
            self._emit('models_state', generation, loading=True)
            if self._current(generation):
                self._pool.submit(self._load_models, generation)
            return True

    def _load_models(self, generation):
        try:
            self._connect(generation)
            self._emit('models', generation, models=self._models,
                       default_model=self.default_model, default_effort=None)
        except Exception:
            if self._current(generation):
                message = STOP_FAILED if self._failed_server else (
                    'CLIの起動・接続に失敗しました。実行ファイル、APIキー、CLIの対応バージョンを確認してください。')
                self._emit('models_error', generation, message=message)
        finally:
            with self._lock:
                self._loading_models = False
                self._emit('models_state', loading=False)

    def set_approval_reviewer(self, reviewer):
        # A persisted Codex choice must not silently become an ACP auto-allow mode.
        if reviewer not in ('user', 'auto_review'):
            raise ValueError('未対応の承認方法です。')
        self.approvals_reviewer = 'user'

    def set_approval_mode(self, mode):
        with self._lock:
            if self._closed or self._busy or self._loading_models:
                raise RpcError('作業・接続中は承認方法を変更できません。')
            if mode not in {value for value, _ in self.approval_modes}:
                raise ValueError('未対応の承認方法です。')
            if self._session_id and mode not in self._available_modes:
                raise RpcError('このCLIは指定した承認方法に対応していません。')
            if self.save_approval_mode:
                self.save_approval_mode(mode)
            self.approval_mode = mode

    def send(self, text, model=None, effort=None, files=None):
        text = text.strip()
        # A chat message must not become an agent CLI slash/shell command.
        prompt_text = '利用者からの依頼:\n\n' + text if text.startswith(('/', '$')) else text
        prompt = [{'type': 'text', 'text': prompt_text}]
        paths = []
        for value in files or []:
            path = Path(value)
            if not path.is_absolute() or not path.is_file():
                raise RpcError('対象ファイルが見つかりません。')
            paths.append(str(path))
            prompt.append({'type': 'resource_link', 'uri': self.file_uri(path), 'name': path.name})
        with self._lock:
            if self._closed:
                raise RpcError('この会話は終了しています。')
            if self._busy:
                raise RpcError('実行中です。完了を待つか、中断してください。')
            if self._failed_server:
                raise RpcError(STOP_FAILED)
            if not text:
                raise RpcError('お願いを入力してください。')
            model = model or self.default_model
            if not any(entry['model'] == model for entry in self._models) or effort is not None:
                raise RpcError('利用可能なモデルを選んでください。')
            self._busy = True
            self._summary_result_token = None
            self._attached_paths = tuple(paths)
            self._interrupt_requested = False
            self._text = ''
            self._item_id = uuid.uuid4().hex
            self._tools.clear()
            generation = self._generation
            display = text + ('\n\n対象ファイル:\n' + '\n'.join(paths) if paths else '')
            self._emit('user', generation, text=display, started_at=time.monotonic())
            self._emit('state', generation, busy=True, message=f'{self.assistant_name}に接続しています…')
            if self._current(generation):
                self._pool.submit(self._send, generation, text, model, prompt)

    def _send(self, generation, text, model, prompt):
        server = None
        try:
            server = self._connect(generation, for_turn=True)
            if not self._current(generation):
                return
            if self.approval_modes and self.approval_mode != self._active_mode:
                if self.approval_mode not in self._available_modes:
                    raise RpcError('このCLIは指定した承認方法に対応していません。')
                self._set_mode(server, self._session_id, self.approval_mode)
                self._active_mode = self.approval_mode
            if self._supports_model_selection:
                server.request('session/set_model', {'sessionId': self._session_id, 'modelId': model}).result(timeout=15)
            with self._lock:
                if not self._current(generation):
                    return
                if self._interrupt_requested:
                    self._finish(generation, 'cancelled')
                    return
                session_id, turn_id = self._session_id, self._item_id
            # Sending to the pipe can block. Closing the session must still be
            # able to acquire the state lock and stop the subprocess.
            future = server.request('session/prompt', {'sessionId': session_id, 'prompt': prompt})
            with self._lock:
                if not self._current(generation):
                    return
                interrupted = self._interrupt_requested
                if not interrupted:
                    self._prompt_future = future
                    if future.done():
                        future.result()
            if interrupted:
                self._dispose_connection(expected_turn=turn_id)
                self._finish(generation, 'cancelled')
                return
            self._emit('submitted', generation, text=text)
            self._emit('state', generation, busy=True, message='実行中…')
            result = future.result(timeout=300)
            self._finish(generation, result.get('stopReason'))
        except Exception:
            if self._current(generation):
                if server is not None:
                    self._dispose_connection(expected_server=server)
                if not self._interrupt_requested and not self._failed_server:
                    self._emit('error', generation, message=(
                        f'{self.assistant_name}の処理に失敗しました。CLIの認証・利用上限を確認してください。'
                        '次の送信は新しい会話として接続します。'))
                self._finish(generation, 'cancelled' if self._interrupt_requested else 'failed')

    def _finish(self, generation, reason):
        with self._lock:
            if not self._current(generation):
                return
            turn_id = self._item_id
            if self._turn_cleanup_in_progress(turn_id):
                self._deferred_finish = (generation, reason)
                return
            server, request_ids = self._take_permissions()
        self._cancel_permissions(server, request_ids)
        with self._lock:
            if not self._current(generation) or self._item_id != turn_id:
                return
            if self._turn_cleanup_in_progress(turn_id):
                self._deferred_finish = (generation, reason)
                return
            cancelled = self._interrupt_requested or reason == 'cancelled'
            status = 'interrupted' if cancelled else 'completed' if reason == 'end_turn' else 'incomplete'
            if reason == 'failed' or self._failed_server:
                status = 'failed'
            if self._text:
                self._emit('assistant', generation, item_id=self._item_id, text=self._text)
            self._busy = False
            self._prompt_future = None
            self._emit('requests_clear', generation)
            message = {'completed': '入力を待っています。', 'interrupted': '中断しました。',
                       'failed': '作業に失敗しました。', 'incomplete': '作業が途中で終了しました。'}[status]
            self._emit('state', generation, conversation_scoped=True, busy=False, message=message, status=status)

    def _event(self, generation, server, message):
        with self._lock:
            if (not self._current(generation) or self._server is not server
                    or message.get('method') != 'session/update'):
                return
            params = message.get('params') or {}
            if params.get('sessionId') != self._session_id or not self._busy:
                return
            update = params.get('update') or {}
            kind = update.get('sessionUpdate')
            if kind == 'agent_message_chunk' and not self._interrupt_requested:
                content = update.get('content') or {}
                if content.get('type') == 'text' and isinstance(content.get('text'), str):
                    if (self._changing_mode is not None and self.mode_notice_filter
                            and self.mode_notice_filter(content['text'], self._changing_mode)):
                        return
                    self._text += content['text']
                    self._emit('delta', generation, item_id=self._item_id, text=content['text'])
            elif kind in ('tool_call', 'tool_call_update'):
                call_id = update.get('toolCallId')
                if not isinstance(call_id, str):
                    return
                tool = self._tools.setdefault(call_id, {})
                tool.update(update)
                self._emit('progress', generation, item={'type': tool.get('kind', '作業'),
                           'command': tool.get('title', '作業'), 'details': tool},
                           completed=tool.get('status') in ('completed', 'failed'))

    def _request(self, generation, server, message):
        with self._lock:
            if self._server is not server or not self._current(generation):
                return
            turn_id = self._item_id
            method, request_id = message.get('method'), message['id']
            if method == 'session/request_permission':
                outcome, event = self._permission_request(generation, request_id, message.get('params') or {})
        # The reader thread may need to write a reply. Keep the state lock
        # available so close can stop the server even if its pipe is full.
        if method != 'session/request_permission':
            server.reject(request_id)
        elif outcome is not None:
            server.respond(request_id, {'outcome': outcome})
            if event is not None:
                kind, data = event
                with self._lock:
                    if self._server is server and self._item_id == turn_id:
                        self._emit(kind, generation, **data)

    def _permission_request(self, generation, request_id, params):
        cancelled = {'outcome': 'cancelled'}
        if params.get('sessionId') != self._session_id or not self._busy or self._interrupt_requested:
            return cancelled, None
        options = [option for option in params.get('options', [])
                   if option.get('kind') in ('allow_once', 'reject_once') and isinstance(option.get('optionId'), str)]
        if not any(option['kind'] == 'allow_once' for option in options):
            return cancelled, ('error', {'message': '今回だけ許可できない要求を拒否しました。'})
        tool = params.get('toolCall') or {}
        details = {**self._tools.get(tool.get('toolCallId'), {}), **tool}
        # Product-specific exceptions must identify the exact request and current input.
        # Never bypass arbitrary CLI permission requests just because the mode is YOLO.
        if self.permission_policy and self.permission_policy(
                details, self._attached_paths, self._active_mode):
            option = next(option for option in options if option['kind'] == 'allow_once')
            event = ('progress', {'item': {
                'type': 'read', 'command': details.get('title', '添付ファイルの読み取り'),
                'details': details}, 'completed': True})
            return {'outcome': 'selected', 'optionId': option['optionId']}, event
        self._requests[request_id] = options
        self._emit('request', generation, request_id=request_id, method='agent/permission', params={
            'reason': details.get('title', 'この操作を今回だけ許可しますか？'),
            'item': details, 'options': options,
        })
        return None, None

    def answer(self, request_id, result, remember=False):
        with self._lock:
            options = self._requests.get(request_id)
            if options is None or not self._server:
                return False
            if remember:
                raise RpcError('この接続では許可を記憶できません。')
            option = next((option for option in options if option['optionId'] == result.get('option_id')), None)
            cancel = result.get('cancel') is True
            if not cancel and option is None:
                raise RpcError('要求に含まれる今回限りの選択肢を選んでください。')
            turn_id = self._item_id
            if not cancel:
                server, generation = self._server, self._generation
                self._requests.pop(request_id)
                self._pool.submit(self._answer_permission, server, generation, turn_id, request_id, option['optionId'])
        if cancel:
            self.interrupt(expected_turn=turn_id)
        return True

    def _answer_permission(self, server, generation, turn_id, request_id, option_id):
        with self._lock:
            if (not self._current(generation) or self._server is not server
                    or self._item_id != turn_id or not self._busy or self._interrupt_requested):
                return
        try:
            server.respond(request_id, {'outcome': {'outcome': 'selected', 'optionId': option_id}})
        except Exception:
            if self._current(generation):
                self._dispose_connection(expected_turn=turn_id)
            return
        with self._lock:
            if self._current(generation) and self._item_id == turn_id:
                self._emit('request_resolved', generation, request_id=request_id)

    def _take_permissions(self):
        server, request_ids = self._server, tuple(self._requests)
        self._requests.clear()
        return server, request_ids

    @staticmethod
    def _cancel_permissions(server, request_ids):
        if server:
            for request_id in request_ids:
                try:
                    server.respond(request_id, {'outcome': {'outcome': 'cancelled'}})
                except Exception:
                    pass

    def interrupt(self, *, expected_turn=None):
        with self._lock:
            summary = self._summary if expected_turn is None else None
            if summary is None:
                if (self._closed or not self._busy or self._interrupt_requested
                        or (expected_turn is not None and self._item_id != expected_turn)):
                    return
                self._interrupt_requested = True
                generation = self._generation
                turn_id = self._item_id
                self._emit('requests_clear', generation)
                self._emit('state', generation, busy=True, message='中断しています…')
                self._background_cleanup(lambda: self._interrupt(generation, turn_id))
                return
        summary.interrupt()

    def _turn_cleanup_in_progress(self, turn_id):
        return turn_id is not None and turn_id in (self._cancel_notice_turn, self._stopping_turn)

    def _take_deferred_finish(self, turn_id):
        if self._turn_cleanup_in_progress(turn_id):
            return None
        completion, self._deferred_finish = self._deferred_finish, None
        return completion

    def _interrupt(self, generation, turn_id):
        deadline = None
        try:
            with self._lock:
                if (not self._current(generation) or self._item_id != turn_id
                        or not self._busy or not self._interrupt_requested):
                    return
                future = self._prompt_future
                server, request_ids = self._take_permissions()
                session_id = self._session_id
                # Until the cancel is written, a completed prompt must not make
                # the session available for a new turn on this connection.
                self._cancel_notice_turn = turn_id
            if future is None:
                self._dispose_connection(expected_turn=turn_id)
            else:
                # A separate deadline can close the transport even if the
                # cancellation writer is waiting for another pipe write.
                deadline = threading.Timer(INTERRUPT_TIMEOUT_SECONDS, self._interrupt_deadline,
                                           args=(generation, turn_id))
                deadline.daemon = False
                deadline.start()
                self._cancel_permissions(server, request_ids)
                if server and session_id and not future.done():
                    server.notify('session/cancel', {'sessionId': session_id})
                future.result(timeout=INTERRUPT_TIMEOUT_SECONDS)
        except Exception:
            if self._current(generation):
                self._dispose_connection(expected_turn=turn_id)
        finally:
            if deadline is not None:
                deadline.cancel()
            with self._lock:
                if turn_id is not None and self._cancel_notice_turn == turn_id:
                    self._cancel_notice_turn = None
                    completion = self._take_deferred_finish(turn_id)
                else:
                    completion = None
            if completion is not None:
                self._finish(*completion)

    def _interrupt_deadline(self, generation, turn_id):
        self._dispose_connection(expected_turn=turn_id, interrupt_generation=generation)

    def _detach_connection(self):
        # Publish the stop before dropping the server, while holding the state lock.
        server, self._server = self._server, None
        self._session_id = None
        self._requests.clear()
        if server:
            self._connection_stop = threading.Event()
            self._stopping_turn = self._item_id if self._busy else None
        return server

    def _wait_for_connection_stop(self):
        with self._lock:
            stopping = self._connection_stop
        if stopping is not None:
            stopping.wait()

    def _stop_connection(self, server):
        failed = False
        try:
            server.close()
        except Exception:
            failed = True
        finally:
            with self._lock:
                self._failed_server = server if failed else None
                turn_id, self._stopping_turn = self._stopping_turn, None
                self._connection_stop.set()
                self._connection_stop = None
                completion = self._take_deferred_finish(turn_id)
            if failed:
                self._emit('error', message=STOP_FAILED, preserve_summary=True)
            if completion is not None:
                self._finish(*completion)

    def _dispose_connection(self, expected_turn=None, *, interrupt_generation=None, expected_server=None):
        with self._lock:
            if expected_server is not None and self._server is not expected_server:
                return
            if expected_turn is not None and (self._item_id != expected_turn or not self._busy):
                return
            if interrupt_generation is not None and (
                    not self._current(interrupt_generation) or self._cancel_notice_turn != expected_turn):
                return
            server = self._detach_connection()
        if server:
            self._stop_connection(server)

    def _disconnected(self, generation, server=None):
        # Pending requests fail on the reader thread; the waiting worker owns cleanup.
        with self._lock:
            if (not self._current(generation) or not self._server
                    or (server is not None and server is not self._server)):
                return
            if self._session_id is None:
                self._initializing_disconnected = True
                return
            summarizing = self._summary is not None
            if self._busy and not summarizing:
                return
            old = self._detach_connection()
            self._generation += 1
            self._background_cleanup(lambda: self._stop_connection(old))
            self._emit('error', preserve_summary=True,
                       message=f'{self.assistant_name}との接続が切れました。次の送信で新しい会話を開始します。')
            if summarizing:
                self._emit('state', busy=True, message='引き継ぎ用の要約を作成中…')
            else:
                self._emit('state', busy=False, message='再接続を待っています。', idle_disconnect=True)

    def reset(self):
        with self._lock:
            if self._closed:
                raise RpcError('この会話は終了しています。')
            if self._busy or self._loading_models:
                raise RpcError('実行中の処理を終えてから、新しいお願いを始めてください。')
            self._generation += 1
            self._conversation_generation += 1
            self._summary_result_token = None
            self._tools.clear()
            self._text = ''
            old = self._detach_connection()
            if old:
                self._background_cleanup(lambda: self._stop_connection(old))
            self._emit('reset')

    def summarize(self, conversation, model=None, effort=None):
        if not conversation.strip():
            raise RpcError('会話があり、実行が終わってから要約してください。')
        text, failed = [], []

        def receive(kind, data):
            with self._lock:
                if self._closed or self._summary is not summary:
                    return
                if kind == 'assistant':
                    text[:] = [data['text']]
                elif kind in ('error', 'request'):
                    failed.append(True)
                elif kind == 'state' and not data['busy']:
                    self._busy = False
                    self._summary = None
                    if data.get('status') == 'completed' and text and not failed:
                        self._emit('summary', text='以下は前の会話からの引き継ぎです。\n\n' + text[0])
                    else:
                        self._emit('error', message='要約を作成できませんでした。')
                    self._emit('state', busy=False, message='入力を待っています。')

            if kind == 'request':
                summary.answer(data['request_id'], {'cancel': True})
            elif kind == 'state' and not data['busy']:
                summary.close(wait=False)

        def launch(directory, instructions):
            return self.launch(directory, instructions, summary=True)

        with self._lock:
            if self._closed or self._busy:
                raise RpcError('会話があり、実行が終わってから要約してください。')
            summary = Session(receive, dispatch=self.dispatch, launch=launch,
                              instructions=self.summary_instructions, summary_instructions=self.summary_instructions,
                              assistant_name=self.assistant_name, default_model=self.default_model,
                              process_factory=self.process_factory, required_mode=self.required_mode,
                              file_uri=self.file_uri, mode_notice_filter=self.mode_notice_filter)
            summary._models = self._models
            self._summary = summary
            self._summary_result_token = object()
            self._busy = True
            try:
                summary.send('次の会話を要約してください。\n\n' + conversation, model, effort)
            except Exception:
                if not self._closed and self._summary is summary:
                    self._summary = None
                    self._busy = False
                    self._emit('state', busy=False, message='要約を開始できませんでした。')
                summary.close(wait=False)
                raise
            if self._summary is summary:
                self._emit('state', busy=True, message='引き継ぎ用の要約を作成中…')

    @staticmethod
    def _background_cleanup(callback):
        # Keep interpreter shutdown waiting for process-group termination and cleanup.
        thread = threading.Thread(target=callback, name='acp-cleanup', daemon=False)
        thread.start()
        return thread

    def close(self, wait=True):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._generation += 1
            # Closing the transport ends pending requests without pipe writes.
            self._requests.clear()
            summary, self._summary = self._summary, None

        def cleanup():
            if summary:
                summary.close()
            self._dispose_connection()
            with self._connect_lock:
                self._wait_for_connection_stop()
                if self._failed_server is not None:
                    try:
                        self._failed_server.close()
                    except Exception:
                        logging.getLogger(__name__).exception(
                            'ACP transport did not stop on tab close; retaining %s', self._scratch)
                        return
                    self._failed_server = None
                shutil.rmtree(self._scratch)

        if wait:
            cleanup()
        else:
            self._background_cleanup(cleanup)
        self._pool.shutdown(wait=False, cancel_futures=True)
