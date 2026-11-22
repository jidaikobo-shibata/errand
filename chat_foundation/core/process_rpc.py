"""Bidirectional JSONL process transport, independent of agents, products and GTK."""
from concurrent.futures import Future
import json
import os
from pathlib import Path
import signal
import subprocess
import threading
import time


class RpcError(RuntimeError):
    pass


class JsonRpcProcess:
    MAX_LINE = 8 * 1024 * 1024

    def __init__(self, command, cwd, on_event, on_request, on_disconnect, *, environment=None, jsonrpc=None, label="エージェント"):
        self.environment, self.jsonrpc, self.label = environment, jsonrpc, label
        self.command = list(command)
        self.cwd = str(cwd)
        self.on_event = on_event
        self.on_request = on_request
        self.on_disconnect = on_disconnect
        self._lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._close_lock = threading.Lock()
        self._pending = {}
        self._next_id = 0
        self._process = None
        self._closed = False
        self._read_error = None
        self._stopped = False
        self._stderr = []
        self._readers = []

    def start(self):
        env = os.environ.copy() if self.environment is None else dict(self.environment)
        executable = Path(self.command[0])
        if executable.is_absolute():
            # nvm's Codex wrapper uses /usr/bin/env node. Pair it with its Node.
            env["PATH"] = str(executable.parent) + os.pathsep + env.get("PATH", "/usr/bin:/bin")
        # A nested app-server must not inherit the parent's tool-call identity.
        for key in ["CODEX_THREAD_ID", "CODEX_SESSION_ID", "CODEX_PLUGIN_METRICS_OUTPUT"]:
            env.pop(key, None)
        with self._lock:
            if self._closed:
                raise RpcError("接続を終了しました。")
            self._process = subprocess.Popen(
                self.command, cwd=self.cwd, env=env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                start_new_session=True,
            )
            self._readers = [threading.Thread(target=target, daemon=True)
                             for target in (self._read_stdout, self._read_stderr)]
            for reader in self._readers:
                reader.start()

    def request(self, method, params=None):
        future = Future()
        with self._lock:
            if self._read_error is not None:
                future.set_exception(RpcError(self._read_error))
                return future
            self._next_id += 1
            request_id = self._next_id
            self._pending[request_id] = future
        try:
            self._write({"id": request_id, "method": method, "params": params or {}})
        except Exception as error:
            with self._lock:
                pending = self._pending.pop(request_id, None)
            if pending is not None:
                pending.set_exception(error)
        return future

    def notify(self, method, params=None):
        self._write({"method": method, "params": params or {}})

    def respond(self, request_id, result):
        self._write({"id": request_id, "result": result})

    def reject(self, request_id, message="このクライアントでは対応していない要求です。"):
        self._write({"id": request_id, "error": {"code": -32601, "message": message}})

    def _write(self, message):
        if self.jsonrpc is not None:
            message = {"jsonrpc": self.jsonrpc, **message}
        data = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
        with self._write_lock:
            if self._closed or self._read_error is not None or not self._process or self._process.poll() is not None:
                raise RpcError(f"{self.label}との接続が終了しています。新しいお願いで再接続してください。")
            try:
                self._process.stdin.write(data)
                self._process.stdin.flush()
            except (OSError, ValueError) as error:
                raise RpcError(f"{self.label}への送信に失敗しました。") from error

    def _read_stdout(self):
        error = None
        try:
            while True:
                line = self._process.stdout.readline(self.MAX_LINE + 1)
                if not line:
                    break
                if len(line) > self.MAX_LINE:
                    raise RpcError(f"{self.label}からの応答が大きすぎます。")
                message = json.loads(line)
                if not isinstance(message, dict):
                    raise RpcError(f"{self.label}から不正な形式の応答を受け取りました。")
                if "method" in message:
                    if "id" in message:
                        self.on_request(message)
                    else:
                        self.on_event(message)
                elif "id" in message:
                    response_error = None
                    if "error" in message:
                        payload = message["error"]
                        if not isinstance(payload, dict):
                            raise RpcError(f"{self.label}から不正な形式の応答を受け取りました。")
                        response_error = RpcError(payload.get("message", f"{self.label}のエラー"))
                    with self._lock:
                        future = self._pending.pop(message["id"], None)
                    if future and not future.done():
                        if response_error is not None:
                            future.set_exception(response_error)
                        else:
                            future.set_result(message.get("result", {}))
        except Exception as exc:
            error = exc
        finally:
            error = error or RpcError(f"{self.label}との接続が切れました。新しいお願いで再接続してください。")
            with self._lock:
                disconnected = not self._closed
                if disconnected:
                    self._read_error = str(error)
            if disconnected:
                self._fail_pending(error)
                self.on_disconnect(str(error))

    def _read_stderr(self):
        # Keep a bounded diagnostic tail in memory; never persist account data.
        while True:
            line = self._process.stderr.readline(4096)
            if not line:
                break
            with self._lock:
                self._stderr.append(line.decode("utf-8", errors="replace"))
                self._stderr = self._stderr[-20:]

    def _fail_pending(self, error):
        with self._lock:
            pending, self._pending = self._pending, {}
        for future in pending.values():
            if not future.done():
                future.set_exception(error)

    def close(self):
        with self._close_lock:
            self._close()

    def _close(self):
        with self._lock:
            first_close = not self._closed
            self._closed = True
        if first_close:
            self._fail_pending(RpcError("接続を終了しました。"))
        process = self._process
        if not process or self._stopped:
            return
        # Signal the entire private group, even if its original leader exited.
        if self._signal_group(signal.SIGTERM):
            deadline = time.monotonic() + 1
            while time.monotonic() < deadline:
                if not self._signal_group(0):
                    break
                time.sleep(0.02)
            else:
                self._signal_group(signal.SIGKILL)
        process.wait(timeout=2)
        for reader in self._readers:
            if reader is not threading.current_thread():
                reader.join(timeout=2)
        # Do not block on a stream lock owned by an outstanding reader.
        for stream, reader in zip((process.stdout, process.stderr), self._readers):
            if not reader.is_alive():
                stream.close()
        process.stdin.close()
        self._stopped = True

    def _signal_group(self, sig):
        for attempt in range(2):
            # macOS can report EPERM for a group with only an unreaped zombie.
            # Reap the leader first; its surviving children still need a signal.
            self._process.poll()
            try:
                os.killpg(self._process.pid, sig)
            except ProcessLookupError:
                return False
            except PermissionError as error:
                # macOS can deny signals while exit is still in progress and
                # poll() still reports a running leader. Confirm exit before
                # retrying; never suppress a denial for a live process/group.
                if attempt:
                    raise
                try:
                    self._process.wait(timeout=0.1)
                except subprocess.TimeoutExpired:
                    raise error
            else:
                return True
