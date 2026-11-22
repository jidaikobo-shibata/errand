from pathlib import Path
from queue import Queue
import shutil
import sys
import threading
import unittest
from unittest.mock import patch

from errand.login import Login, validate_login_url
from errand.protocol import AppServer, RpcError


class LoginTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.finished = threading.Event()
        self.browser = threading.Event()
        self.command = [sys.executable, str(Path(__file__).parent / "fake_server.py")]
        self.login = None

    def emit(self, kind, data):
        self.events.append((kind, data))
        if kind == "state" and not data["active"]:
            self.finished.set()
        if kind == "browser":
            self.browser.set()

    def run_login(self, *flags):
        self.login = Login(self.emit, command=self.command + list(flags))
        self.assertTrue(self.login.start())
        self.assertTrue(self.finished.wait(5), "Login did not finish")

    def tearDown(self):
        if self.login:
            self.login.close()

    def test_login_uses_product_connection_identity(self):
        from chat_foundation.codex.connection import initialize
        info = {"name": "example", "title": "Example", "version": "1"}
        self.login = Login(self.emit, command=self.command, client_info=info)
        with patch('chat_foundation.codex.login.initialize', wraps=initialize) as handshake:
            self.login.start()
            self.assertTrue(self.finished.wait(5))
        self.assertEqual(handshake.call_args.args[1], info)
        self.assertIn('success', [kind for kind, _ in self.events])

    def test_browser_login_completion(self):
        self.run_login("--signed-out")
        self.assertTrue(self.browser.is_set())
        self.assertIn("success", [kind for kind, _ in self.events])
        self.assertNotIn("error", [kind for kind, _ in self.events])

    def test_existing_account_is_reused(self):
        self.run_login()
        self.assertFalse(self.browser.is_set())
        self.assertIn("success", [kind for kind, _ in self.events])

    def test_login_directory_is_removed_after_process_stops(self):
        original_close = AppServer.close
        directories = []

        def observe_close(server):
            directory = Path(server.cwd)
            self.assertTrue(directory.is_dir())
            directories.append(directory)
            original_close(server)

        with patch.object(AppServer, "close", observe_close):
            self.run_login()
        self.assertEqual(len(directories), 1)
        self.assertFalse(directories[0].exists())

    def test_cleanup_failure_releases_busy_state(self):
        original_close = AppServer.close

        directories = []

        def fail_after_close(server):
            directories.append(Path(server.cwd))
            original_close(server)
            raise PermissionError("cleanup denied")

        with patch.object(AppServer, "close", fail_after_close), \
                self.assertLogs("chat_foundation.codex.login", level="ERROR"):
            self.run_login()
        self.addCleanup(shutil.rmtree, directories[0], ignore_errors=True)
        self.assertTrue(directories[0].is_dir())
        self.assertFalse(self.login._active)
        self.assertIn(("error", {"message": "cleanup denied"}), self.events)

    def test_provider_without_openai_auth_is_reused(self):
        self.run_login("--no-auth-needed")
        self.assertFalse(self.browser.is_set())
        self.assertIn("success", [kind for kind, _ in self.events])

    def test_untrusted_login_url_is_rejected(self):
        self.run_login("--signed-out", "--unsafe-login")
        self.assertFalse(self.browser.is_set())
        self.assertIn("error", [kind for kind, _ in self.events])

    def test_cancel_stops_listener_without_success(self):
        self.login = Login(self.emit, command=self.command + ["--signed-out", "--wait-login"])
        self.assertTrue(self.login.start())
        self.assertTrue(self.browser.wait(3))
        self.assertFalse(self.login.start())
        self.login.cancel()
        self.assertTrue(self.finished.wait(3))
        self.assertNotIn("success", [kind for kind, _ in self.events])
        self.assertNotIn("error", [kind for kind, _ in self.events])

    def test_cancel_suppresses_a_queued_browser_open(self):
        callbacks = Queue()
        self.login = Login(self.emit, dispatch=callbacks.put,
                           command=self.command + ["--signed-out", "--wait-login"])
        self.assertTrue(self.login.start())
        callbacks.get(timeout=3)()  # Active state.
        open_browser = callbacks.get(timeout=3)
        self.login.cancel()
        open_browser()
        self.assertFalse(self.browser.is_set())
        callbacks.get(timeout=3)()  # Finished state.
        self.assertTrue(self.finished.is_set())

    def test_login_urls_require_official_https_origin(self):
        self.assertEqual(validate_login_url("https://auth.openai.com/oauth/authorize"),
                         "https://auth.openai.com/oauth/authorize")
        for url in ("http://auth.openai.com/login", "https://auth.openai.com.evil.test/login",
                    "https://attacker@auth.openai.com/login", "https://auth.openai.com:444/login",
                    "file:///tmp/login", "https://example.com/login"):
            with self.subTest(url=url), self.assertRaises((RpcError, ValueError)):
                validate_login_url(url)
