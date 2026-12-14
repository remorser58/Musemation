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

    def guided(self, args, answers):
        output = io.StringIO()
        launches = []
        with mock.patch.dict(os.environ, self.env), redirect_stdout(output), \
                mock.patch.object(sys.stdin, "isatty", return_value=True), \
                mock.patch.object(output, "isatty", return_value=True), \
                mock.patch("builtins.input", side_effect=answers), \
                mock.patch.object(server, "main", side_effect=lambda: launches.append(sys.argv[:])):
            api.main(args)
        return launches, output.getvalue()

    def test_first_run_through_provider_login_then_reuse_and_add_profile(self):
        import browser_bridge
        port, worker = ports()
        duet = MODEL == "duetomation"
        blocked = ["3"] if duet else []
        def ready(number):
            if duet:
                return {"code":"browser_channel_selected", "ready":False,
                        "account_identity_verified":True, "channel":"chan_" + str(number) * 8}
            return {"code":"ready", "ready":True}

        with mock.patch.object(api, "browser_requirements", return_value=sys.executable), \
                mock.patch.object(browser_bridge.BrowserBridge, "status",
                                  side_effect=[{"code":"login_required", "ready":False}, ready(1), ready(2)]), \
                mock.patch.object(api.time, "sleep"):
            args = ["start", "--chromium", sys.executable, "--port", str(port), "--worker-port", str(worker)]
            launches, output = self.guided(args, ["x", "", *blocked])
            self.assertEqual(len(launches), 1)
            self.assertIn("--browser-chromium", launches[0])
            self.assertIn("login_required", output)
            self.assertIn(f"127.0.0.1:{port}/v1", output)
            saved = api.read_config(self.home)
            self.assertEqual(saved["url"], "https://claude.ai/duet/chan_11111111" if duet
                             else "https://muse.ai/thread/new")
            before = server.keys(self.home)
            self.assertFalse(any(k in output for k in before.values()))
            from browser_bridge import BrowserBridge
            with BrowserBridge(MODEL, self.home, sys.executable) as bridge:
                bridge._prepare()
            # Enter reuses the saved profile without opening a second login flow.
            repeat, _ = self.guided([], ["", *blocked])
            self.assertEqual(repeat, launches)
            again, _ = self.guided([], ["2", "default", "new-user", *blocked])
            self.assertEqual(len(again), 1)
            updated = api.read_config(self.home)
            self.assertEqual(updated["url"], saved["url"])
            self.assertEqual(updated["browser_accounts"]["new-user"],
                             "https://claude.ai/duet/chan_22222222" if duet else "https://muse.ai/thread/new")
            self.assertEqual(server.keys(self.home), before)
            if duet:
                self.assertEqual(Ledger(self.home / "jobs.sqlite3").billing(), "blocked")

    def test_interrupted_login_leaves_saved_configuration_unchanged(self):
        from browser_bridge import BrowserBridge
        cmd = ["setup", "--chromium", sys.executable]
        if MODEL == "duetomation":
            cmd.extend(["--url", "https://claude.ai/duet/chan_12345678"])
        result = self.command(*cmd)
        self.assertEqual(result.returncode, 0, result.stderr)
        before = (self.home / api.CONFIG_NAME).read_bytes()
        with mock.patch.object(api, "browser_requirements", return_value=sys.executable), \
                mock.patch.object(BrowserBridge, "status", side_effect=KeyboardInterrupt):
            launches, _ = self.guided(["start", "--account", "other"], [])
        self.assertEqual(launches, [])
        self.assertEqual((self.home / api.CONFIG_NAME).read_bytes(), before)

    def test_port_conflict_is_resolved_before_saving_and_starting(self):
        port, worker = ports()
        with socket.socket() as occupied:
            occupied.bind(("127.0.0.1", port))
            occupied.listen()
            args = ["start", "--backend", "connector", "--port", str(port), "--worker-port", str(worker)]
            launches, _ = self.guided(args, ["", *(["3"] if MODEL == "duetomation" else [])])
            saved = api.read_config(self.home)
            self.assertNotEqual(saved["port"], port)
            self.assertEqual(saved["worker_port"], worker)
            self.assertEqual(launches[0][launches[0].index("--port") + 1], str(saved["port"]))

    def test_immediate_restart_keeps_the_ports_after_a_connection_closed(self):
        with socket.socket() as occupied, socket.socket() as spare:
            occupied.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            occupied.bind(("127.0.0.1", 0))
            spare.bind(("127.0.0.1", 0))
            occupied.listen()
            config = {"port":occupied.getsockname()[1], "worker_port":spare.getsockname()[1]}
            with socket.create_connection(occupied.getsockname(), timeout=2) as client:
                peer, _ = occupied.accept()
                peer.close()
                self.assertEqual(client.recv(1), b"")
        original = config.copy()
        with mock.patch.object(api, "choose", side_effect=AssertionError("spurious conflict")):
            api.select_ports(config)
        self.assertEqual(config, original)

    def test_doctor_does_not_initialize_or_send_and_status_guides_recovery(self):
        for cmd in ("doctor", "status", "start"):
            result = self.command(cmd, "--backend", "connector")
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("Traceback", result.stdout + result.stderr)
            self.assertFalse(self.home.exists())
        port, worker = ports()
        self.assertEqual(self.command("setup", "--backend", "connector", "--port", str(port),
                                      "--worker-port", str(worker)).returncode, 0)
        check = self.command("doctor")
        self.assertEqual(check.returncode, 0, check.stderr)
        self.assertIn(f"127.0.0.1:{port}/v1", check.stdout)
        stopped = self.command("status")
        self.assertNotEqual(stopped.returncode, 0)
        self.assertIn("start", stopped.stderr)
        self.assertNotIn("Traceback", stopped.stderr)
        for secret in server.keys(self.home).values():
            self.assertNotIn(secret, check.stdout + stopped.stderr)

    def test_running_instance_routes_to_real_account_controls_without_restarting(self):
        import client
        port, worker = ports()
        self.assertEqual(self.command("setup", "--backend", "connector", "--port", str(port),
                                      "--worker-port", str(worker)).returncode, 0)
        with server.instance(self.home), mock.patch.object(api, "read_status", return_value=(200, {"code":"ready"})), \
                mock.patch.object(client, "status", return_value={
                "api_product":{"name":api.PRODUCT}}), mock.patch.object(client, "request") as call, \
                mock.patch.object(client, "account_control") as change:
            call.return_value = {"paused":None, "data":[{"account":"default", "paused":None,
                                 "dispatches_5h":0, "cap_5h":None, "in_flight":0}]}
            with self.assertRaises(SystemExit) as exit_menu:
                self.guided([], ["2", "2", "q"])
            self.assertEqual(exit_menu.exception.code, 0)
            change.assert_called_once_with("default", "pause")
            self.assertEqual(call.call_count, 2)

    def test_browser_requirement_failure_can_be_fixed_in_the_same_session(self):
        with mock.patch.object(api, "browser_requirements", side_effect=[SystemExit("Missing Chrome"), sys.executable]) as check, \
                mock.patch.object(api, "sign_in", side_effect=KeyboardInterrupt):
            launches, _ = self.guided([], ["1", "2", sys.executable])
            self.assertFalse(launches)
            self.assertEqual(check.call_args.args[0], sys.executable)
            self.assertFalse((self.home / api.CONFIG_NAME).exists())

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

    def test_first_setup_nudges_star_once(self):
        first = self.command("setup", "--backend", "connector")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn(api.REPO_URL, first.stdout)
        second = self.command("setup", "--backend", "connector")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertNotIn(api.REPO_URL, second.stdout)
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertFalse(api.nudge_star_once(False))
        self.assertEqual(out.getvalue(), "")


if __name__ == "__main__":
    unittest.main()

