"""Setup, persistent configuration and foreground process contract using private temporary state."""
from contextlib import redirect_stdout
import http.client
import io
import json
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

import api_product as api
from ledger import Ledger, MODELS
import server

ROOT = Path(__file__).resolve().parents[1]
MODEL = MODELS[0]
ENTRY = ROOT / (api.ALIAS + ".py")


def ports():
    with socket.socket() as a, socket.socket() as b:
        a.bind(("127.0.0.1", 0))
        b.bind(("127.0.0.1", 0))
        return a.getsockname()[1], b.getsockname()[1]


class ProductSetupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve() / "state"
        self.env = {**os.environ, MODEL.upper() + "_HOME": str(self.home), "PYTHONDONTWRITEBYTECODE": "1"}

    def command(self, *args):
        return subprocess.run([sys.executable, "-B", str(ENTRY), *args], cwd=ROOT, env=self.env,
                              text=True, capture_output=True, timeout=10)

    def test_setup_preserves_keys_and_billing_and_configures_ports(self):
        port, worker = ports()
        result = self.command("setup", "--backend", "connector", "--port", str(port),
                              "--worker-port", str(worker), "--chat-wait", "7")
        self.assertEqual(result.returncode, 0, result.stderr)
        first = {p.name: p.read_bytes() for p in self.home.glob("*.key")}
        for key in first.values():
            self.assertNotIn(key.decode().strip(), result.stdout)
        again = self.command("setup", "--backend", "connector")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(first, {p.name: p.read_bytes() for p in self.home.glob("*.key")})
        config = api.read_config(self.home)
        self.assertEqual((config["port"], config["worker_port"], config["chat_wait"]), (port, worker, 7))
        self.assertEqual(stat.S_IMODE((self.home / api.CONFIG_NAME).stat().st_mode), 0o600)
        db = Ledger(self.home / "jobs.sqlite3")
        if hasattr(db, "billing"):
            self.assertEqual(db.billing(), "blocked")

    def test_missing_existing_key_or_ledger_is_never_regenerated(self):
        created = self.command("setup", "--backend", "connector")
        self.assertEqual(created.returncode, 0, created.stderr)
        owner = self.home / "owner.key"
        backup = owner.read_bytes()
        worker = self.home / (MODEL + ".key")
        original_worker = worker.read_bytes()
        owner.unlink()
        for command in ("setup", "serve", "login"):
            with self.subTest(command=command):
                result = self.command(command, "--backend", "connector")
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(owner.exists())
                self.assertEqual(worker.read_bytes(), original_worker)
        owner.write_bytes(backup)
        owner.chmod(0o600)
        (self.home / "jobs.sqlite3").unlink()
        result = self.command("setup", "--backend", "connector")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.home / "jobs.sqlite3").exists())
        self.assertEqual(owner.read_bytes(), backup)

    def test_unsafe_or_foreign_settings_are_refused(self):
        self.home.mkdir(mode=0o700)
        config = {"schema": 1, "provider": MODEL, "backend": "connector"}
        api.write_config(self.home, config)
        path = self.home / api.CONFIG_NAME
        path.chmod(0o644)
        with self.assertRaises(SystemExit):
            api.read_config(self.home)
        path.chmod(0o600)
        api.write_config(self.home, {**config, "provider": "another_provider"})
        with self.assertRaises(SystemExit):
            api.read_config(self.home)
        api.write_config(self.home, {**config, "port": True})
        with self.assertRaises(SystemExit):
            api.read_config(self.home)
        api.write_config(self.home, {**config, "unknown": "ignored?"})
        with self.assertRaises(SystemExit):
            api.read_config(self.home)

    def test_validated_ports_and_caps_do_not_start_server(self):
        for args in (("--port", "0"), ("--chat-wait", "601"), ("--dispatch-cap", "0"),
                     ("--port", "8087", "--worker-port", "8087")):
            with self.subTest(args=args):
                result = self.command("setup", "--backend", "connector", *args)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse((self.home / api.CONFIG_NAME).exists())

    def test_missing_browser_and_invalid_provider_url_are_clear(self):
        result = self.command("setup", "--chromium", "/does/not/exist")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("Traceback", result.stderr)
        # The executable is only used to validate setup; it is never launched here.
        result = self.command("setup", "--chromium", sys.executable, "--url", "https://example.test/")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("browser_url_refused", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_register_login_and_remove_named_browser_account(self):
        first, second = (("https://claude.ai/duet/chan_12345678", "https://claude.ai/duet/chan_87654321")
                         if MODEL == "duetomation" else ("https://muse.ai/thread/new",) * 2)
        result = self.command("setup", "--chromium", sys.executable, "--url", first)
        self.assertEqual(result.returncode, 0, result.stderr)
        args = ("setup", "--account", "team-a", "--url", second, "--account-cap", "3")
        for _ in range(2):
            result = self.command(*args)
            self.assertEqual(result.returncode, 0, result.stderr)
        saved = api.read_config(self.home)
        self.assertEqual(saved["url"], first)
        self.assertEqual(saved["browser_accounts"], {"team-a": second})
        self.assertEqual(saved["account_cap"], 3)
        with mock.patch.dict(os.environ, self.env), mock.patch("browser_bridge.BrowserBridge") as bridge:
            bridge.return_value.status.side_effect = KeyboardInterrupt
            with redirect_stdout(io.StringIO()):
                api.main(["login", "--account", "team-a"])
            self.assertEqual(bridge.call_args.kwargs["account"], "team-a")
            self.assertEqual(bridge.call_args.kwargs["url"], second)
            bridge.return_value.close.assert_called_once()
        for options in [("--account", "../other"), ("--account-cap", "0"),
                        ("--account", "other", "--url", "https://example.test/")]:
            self.assertNotEqual(self.command("setup", *options).returncode, 0)
        if MODEL == "duetomation":
            self.assertNotEqual(self.command("setup", "--account", "other", "--url", second).returncode, 0)
            self.assertNotEqual(self.command("setup", "--account", "other").returncode, 0)
        self.assertEqual(api.read_config(self.home), saved)
        self.assertNotEqual(self.command("account-remove", "--account", "default").returncode, 0)
        db = Ledger(self.home / "jobs.sqlite3", browser_binding={"default":"a" * 64, "team-a":"b" * 64})
        if hasattr(db, "set_plan_consent"):
            self.assertEqual(db.billing(), "blocked")
            db.set_plan_consent(True)
        job, _ = db.submit("pin", {"account":"team-a", "model":MODEL, "prompt":"local fixture"})
        self.assertNotEqual(self.command("account-remove", "--account", "team-a").returncode, 0)
        db.cancel(job["id"])
        result = self.command("account-remove", "--account", "team-a")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("browser_accounts", api.read_config(self.home))
        self.assertNotEqual(self.command("login", "--account", "team-a").returncode, 0)

    def test_serve_runs_two_isolated_profiles_on_one_owner_api(self):
        from browser_bridge import BrowserBridge
        from browser_queue import BrowserRunner
        import client

        port, worker_port = ports()
        du = MODEL == "duetomation"
        setup = ["setup", "--chromium", sys.executable, "--port", str(port),
                 "--worker-port", str(worker_port), "--account-cap", "1"]
        if du:
            setup += ["--url", "https://claude.ai/duet/chan_12345678"]
        second = ["setup", "--account", "blue"]
        if du:
            second += ["--url", "https://claude.ai/duet/chan_87654321"]
        for cmd in (setup, second):
            result = self.command(*cmd)
            self.assertEqual(result.returncode, 0, result.stderr)
        if du:
            Ledger(self.home / "jobs.sqlite3").set_plan_consent(True)

        def exercise():
            caps = client.request("GET", "/v1/capabilities")
            self.assertEqual(caps["api_product"]["browser_accounts"], ["default", "blue"])
            self.assertEqual(caps["api_product"]["backend"], "browser")
            self.assertEqual(set(runners), {"default", "blue"})
            self.assertNotEqual(runners["default"].bridge.profile_path, runners["blue"].bridge.profile_path)
            for name in ("blue", "default"):
                job = client.request("POST", "/v1/jobs", {"model":api.ALIAS, "account":name,
                                                          "prompt":"local only"}, key=name)
                self.assertTrue(runners[name].once())
                receipt = client.request("GET", "/v1/jobs/" + job["id"])
                self.assertEqual((receipt["account"], receipt["output"]), (name, "done"))
            self.assertEqual(client.request("GET", "/v1/accounts")["paused"], "account_dispatch_cap")
            raise KeyboardInterrupt

        runners = {}

        def register(runner):
            runners[runner.account] = runner
            return runner

        with mock.patch.dict(os.environ, self.env), redirect_stdout(io.StringIO()), \
                mock.patch.object(server.signal, "signal"), mock.patch.object(server.signal, "pause", exercise), \
                mock.patch.object(server, "time", wraps=time) as clock, \
                mock.patch.object(BrowserRunner, "start", register), \
                mock.patch.object(BrowserBridge, "status", return_value={"ready":True, "code":"ready"}), \
                mock.patch.object(BrowserBridge, "ask", return_value=("completed", "done")) as ask:
            os.environ.pop(MODEL.upper() + "_OWNER_KEY", None)
            # Duet waits in signal.pause. Muse sleeps between checks for device work.
            clock.sleep.side_effect = lambda seconds: exercise()
            api.main(["serve"])
        self.assertEqual(ask.call_count, 2)
        self.assertTrue(all(worker.stop.is_set() for worker in runners.values()))

    def test_server_start_uses_persisted_configuration_and_restores_argv(self):
        self.command("setup", "--backend", "connector", "--port", "18081",
                     "--worker-port", "18082", "--chat-wait", "9")
        before = list(sys.argv)
        captured = []
        with mock.patch.dict(os.environ, self.env), mock.patch.object(server, "main",
                side_effect=lambda: captured.append(list(sys.argv))):
            api.main(["serve"])
        self.assertEqual(sys.argv, before)
        self.assertEqual(captured[0][captured[0].index("--port") + 1], "18081")
        self.assertEqual(captured[0][captured[0].index("--chat-wait") + 1], "9")
        self.assertIn("--api-product", captured[0])
        self.assertIn("--keyless-chat", captured[0])
        self.assertNotIn("--browser-chromium", captured[0])

    def test_both_listeners_start_without_dns(self):
        result = self.command("setup", "--backend", "connector")
        self.assertEqual(result.returncode, 0, result.stderr)
        db = Ledger(self.home / "jobs.sqlite3")
        auth = server.keys(self.home)
        with mock.patch.object(socket, "getfqdn", side_effect=AssertionError("DNS unavailable")) as lookup:
            for owner in (True, False):
                with self.subTest(owner=owner):
                    name = "owner" if owner else MODEL
                    listener = server.Endpoint(0, db, {name: auth[name]}, owner, product=owner)
                    self.addCleanup(listener.server_close)
                    self.assertEqual(listener.server_address[0], "127.0.0.1")
                    self.assertEqual(listener.server_name, "127.0.0.1")
                    self.assertEqual(listener.server_port, listener.socket.getsockname()[1])
                    with socket.create_connection(listener.server_address, timeout=1):
                        pass
            lookup.assert_not_called()

    def test_foreground_product_launch_health_and_shutdown(self):
        port, worker = ports()
        init = self.command("setup", "--backend", "connector", "--port", str(port), "--worker-port", str(worker))
        self.assertEqual(init.returncode, 0, init.stderr)
        key = (self.home / "owner.key").read_text().strip()
        process = subprocess.Popen([sys.executable, "-B", str(ENTRY), "serve"], cwd=ROOT, env=self.env,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 5
            while True:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=.5)
                try:
                    conn.request("GET", "/v1/health", headers={"Authorization": "Bearer " + key})
                    response = conn.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertEqual(json.loads(response.read())["status"], "running")
                    break
                except OSError:
                    if process.poll() is not None or time.monotonic() >= deadline:
                        self.fail("product did not start: " + str(process.poll()))
                    time.sleep(.03)
                finally:
                    conn.close()
            status = self.command("status")
            self.assertEqual(status.returncode, 1)
            state = json.loads(status.stdout)
            self.assertFalse(state["ready"])
            self.assertFalse(state["provider_live_verified"])
            self.assertNotIn(key, status.stdout + status.stderr)
        finally:
            process.terminate()
            stdout, stderr = process.communicate(timeout=5)
        self.assertEqual(process.returncode, 0, stderr)
        self.assertNotIn("Traceback", stderr)

    def test_browser_mode_rejects_workspace_and_mixed_flags_before_launch(self):
        self.command("setup", "--backend", "connector")
        commands = [
            ["serve", "--api-product", "--browser-chromium", sys.executable, "--omp-profile"],
            ["serve", "--browser-headless"],
        ]
        for values in commands:
            with self.subTest(values=values):
                result = subprocess.run([sys.executable, "-B", str(ROOT / "server.py"), *values],
                                        cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=5)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("Traceback", result.stderr)


if __name__ == "__main__":
    unittest.main()

