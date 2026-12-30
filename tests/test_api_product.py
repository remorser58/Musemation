"""Setup, persistent configuration and foreground process contract using private temporary state."""
from contextlib import redirect_stdout
import http.client
import io
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

import api_product as api
import host_support as support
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
        # What `aside host profiles` and Chrome list on the computer under test. The real ones are never asked.
        self.aside = []
        self.chrome = []

    def command(self, *args):
        return subprocess.run([sys.executable, "-B", str(ENTRY), *args], cwd=ROOT, env=self.env,
                              encoding="utf-8", capture_output=True, timeout=10)

    def guided(self, args, answers):
        output = io.StringIO()
        launches = []
        with mock.patch.dict(os.environ, self.env), redirect_stdout(output), \
                mock.patch.object(sys.stdin, "isatty", return_value=True), \
                mock.patch.object(output, "isatty", return_value=True), \
                mock.patch("builtins.input", side_effect=answers), \
                mock.patch.object(api, "aside_listing", side_effect=lambda: list(self.aside)), \
                mock.patch.object(api, "chrome_listing", side_effect=lambda: list(self.chrome)), \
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

    PROFILE = "11111111-2222-4333-8444-555555555555"
    OTHER = "66666666-7777-4888-8999-000000000000"

    def channel(self, number):
        return ["--url", "https://claude.ai/duet/chan_" + str(number) * 8] if MODEL == "duetomation" else []

    def test_setup_attaches_releases_and_guards_existing_aside_profiles(self):
        attach = self.command("setup", "--aside-profile", self.PROFILE, *self.channel(1))
        self.assertEqual(attach.returncode, 0, attach.stderr)
        self.assertEqual(api.read_config(self.home)["aside_profiles"], {"default": self.PROFILE})
        self.assertIn(self.PROFILE[:8], attach.stdout)
        saved = (self.home / api.CONFIG_NAME).read_bytes()
        for refused in (["setup", "--account", "team", "--aside-profile", self.PROFILE, *self.channel(2)],
                        ["setup", "--aside-profile", "Default"],
                        ["doctor", "--aside-profile", self.PROFILE],
                        ["setup", "--backend", "connector", "--aside-profile", self.PROFILE]):
            with self.subTest(refused=refused):
                result = self.command(*refused)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual((self.home / api.CONFIG_NAME).read_bytes(), saved)
        team = self.command("setup", "--account", "team", "--aside-profile", self.OTHER, *self.channel(2))
        self.assertEqual(team.returncode, 0, team.stderr)
        self.assertEqual(api.read_config(self.home)["aside_profiles"], {"default": self.PROFILE, "team": self.OTHER})
        removed = self.command("account-remove", "--account", "team")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertEqual(api.read_config(self.home)["aside_profiles"], {"default": self.PROFILE})
        released = self.command("setup", "--aside-profile", "off", "--chromium", sys.executable)
        self.assertEqual(released.returncode, 0, released.stderr)
        self.assertNotIn("aside_profiles", api.read_config(self.home))

    def test_saved_aside_profiles_must_name_registered_accounts_one_profile_each(self):
        self.assertEqual(self.command("setup", "--aside-profile", self.PROFILE, *self.channel(1)).returncode, 0)
        path = self.home / api.CONFIG_NAME
        good = json.loads(path.read_text(encoding="utf-8"))
        for chosen in ({"stranger": self.PROFILE}, {"default": "Default"}, {"default": 7}, [self.PROFILE]):
            with self.subTest(chosen=chosen):
                path.write_text(json.dumps({**good, "aside_profiles": chosen}), encoding="utf-8")
                with self.assertRaises(SystemExit):
                    api.read_config(self.home)
        path.write_text(json.dumps(good), encoding="utf-8")
        self.assertEqual(api.read_config(self.home), good)

    def test_serve_names_the_session_kind_of_the_saved_pool(self):
        self.assertEqual(self.command("setup", "--aside-profile", self.PROFILE, *self.channel(1)).returncode, 0)
        captured = []

        def serve():
            with mock.patch.dict(os.environ, self.env), mock.patch.object(api, "node_requirement"), \
                    mock.patch.object(api, "browser_requirements", return_value=sys.executable), \
                    mock.patch.object(server, "main", side_effect=lambda: captured.append(list(sys.argv))):
                api.main(["serve"])
            return captured[-1]

        attached = serve()
        self.assertIn("--browser-attached", attached)
        self.assertNotIn("--browser-chromium", attached)
        # One account with a window of its own makes the pool need a browser again.
        team = self.command("setup", "--account", "team", "--chromium", sys.executable, *self.channel(2))
        self.assertEqual(team.returncode, 0, team.stderr)
        mixed = serve()
        self.assertIn("--browser-chromium", mixed)
        self.assertNotIn("--browser-attached", mixed)

    def chrome_root(self, *profiles):
        """A folder that holds these Chrome profiles, as Chrome keeps them."""
        root = self.home.parent / "chrome"
        for profile in profiles:
            (root / profile).mkdir(parents=True, exist_ok=True)
            (root / profile / "Preferences").write_text("{}", encoding="utf-8")
        return root

    def start_with_sessions(self, states, answers):
        """Run the first start on a computer whose signed-in profiles show `states` for this provider."""
        import browser_bridge
        port, worker = ports()
        duet = MODEL == "duetomation"
        self.aside = [(profile, "profile", True) for kind, profile in states if kind == "aside"]
        self.chrome = [(profile, "profile", True) for kind, profile in states if kind == "chrome"]
        signed = ({"code": "browser_channel_selected", "ready": False, "account_identity_verified": True,
                   "channel": "chan_11111111"} if duet else {"code": "ready", "ready": True})
        with mock.patch.object(api, "session_states", return_value=states) as looked, \
                mock.patch.object(api.host_os, "find_aside", return_value=sys.executable), \
                mock.patch.object(browser_bridge, "chrome_tools",
                                  return_value={"command": sys.executable, "opener": sys.executable}), \
                mock.patch.object(browser_bridge, "chrome_root",
                                  return_value=self.chrome_root(*(row[0] for row in self.chrome))), \
                mock.patch.object(api, "node_requirement"), \
                mock.patch.object(api, "browser_requirements", return_value=sys.executable), \
                mock.patch.object(browser_bridge.BrowserBridge, "status", return_value=signed), \
                mock.patch.object(api.time, "sleep"):
            launches, _ = self.guided(["start", "--port", str(port), "--worker-port", str(worker)],
                                      ["", *answers, *(["3"] if duet else [])])
        looked.assert_called_once_with(list(states))
        self.assertEqual(len(launches), 1)
        return launches[0], api.read_config(self.home)

    def test_start_offers_a_signed_in_aside_profile_before_a_new_login(self):
        launch, saved = self.start_with_sessions(
            {("aside", self.OTHER): "login_required", ("aside", self.PROFILE): "ready"}, [""])
        self.assertEqual(saved["aside_profiles"], {"default": self.PROFILE})
        self.assertIn("--browser-attached", launch)
        self.assertNotIn("--browser-chromium", launch)
        self.assertFalse((self.home / "browser" / MODEL).exists())

    def test_sign_in_hands_over_a_chrome_window_that_shows_nowhere(self):
        steps = []

        class Bridge:
            url = "https://example.invalid/session"

            def __init__(self, *args, **kwargs):
                self.codes = iter(("browser_window_hidden", "ready"))

            def status(self):
                code = next(self.codes)
                return {"ready": code == "ready", "code": code}

            def show(self, reason=""):
                steps.append(("show", reason))
                return True

            def close(self):
                steps.append(("close", None))

        config = {"backend": "browser", "chrome_profiles": {"default": "Profile 7"}}
        with mock.patch("browser_bridge.BrowserBridge", Bridge), mock.patch.object(api.time, "sleep"), \
                redirect_stdout(io.StringIO()):
            url = api.sign_in(self.home, config, "default", Bridge.url, True)
        # The owner is at the setup: the window comes to them. No other window of theirs is moved for it.
        self.assertEqual((url, [step for step, _ in steps]), (Bridge.url, ["show", "close"]))
        self.assertTrue(steps[0][1].endswith(api.SESSION_HELP["browser_window_hidden"]))

    def test_start_offers_a_signed_in_chrome_profile_before_a_new_login(self):
        launch, saved = self.start_with_sessions(
            {("aside", self.OTHER): "login_required", ("chrome", "Profile 7"): "ready"}, [""])
        self.assertEqual(saved["chrome_profiles"], {"default": "Profile 7"})
        self.assertNotIn("aside_profiles", saved)
        self.assertIn("--browser-attached", launch)
        self.assertNotIn("--browser-chromium", launch)
        self.assertFalse((self.home / "browser" / MODEL).exists())

    def test_start_keeps_a_new_login_first_when_no_profile_is_signed_in(self):
        launch, saved = self.start_with_sessions(
            {("aside", self.OTHER): "login_required", ("chrome", "Profile 7"): "login_required"}, [""])
        self.assertNotIn("aside_profiles", saved)
        self.assertNotIn("chrome_profiles", saved)
        self.assertIn("--browser-chromium", launch)
        self.assertNotIn("--browser-attached", launch)

    def test_setup_attaches_releases_and_guards_existing_chrome_profiles(self):
        attach = self.command("setup", "--chrome-profile", "Profile 7", *self.channel(1))
        self.assertEqual(attach.returncode, 0, attach.stderr)
        self.assertEqual(api.read_config(self.home)["chrome_profiles"], {"default": "Profile 7"})
        self.assertIn("Chrome Profile 7", attach.stdout)
        saved = (self.home / api.CONFIG_NAME).read_bytes()
        for refused in (["setup", "--account", "team", "--chrome-profile", "Profile 7", *self.channel(2)],
                        ["setup", "--chrome-profile", "Profile 0"],
                        ["setup", "--chrome-profile", "../Default"],
                        ["setup", "--chrome-profile", "Profile 8", "--aside-profile", self.PROFILE],
                        ["doctor", "--chrome-profile", "Profile 7"],
                        ["setup", "--backend", "connector", "--chrome-profile", "Profile 7"]):
            with self.subTest(refused=refused):
                result = self.command(*refused)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual((self.home / api.CONFIG_NAME).read_bytes(), saved)
        team = self.command("setup", "--account", "team", "--aside-profile", self.OTHER, *self.channel(2))
        self.assertEqual(team.returncode, 0, team.stderr)
        both = api.read_config(self.home)
        self.assertEqual((both["chrome_profiles"], both["aside_profiles"]), ({"default": "Profile 7"}, {"team": self.OTHER}))
        # An account has one place to sign in: taking another gives the first one up.
        moved = self.command("setup", "--aside-profile", self.PROFILE)
        self.assertEqual(moved.returncode, 0, moved.stderr)
        self.assertNotIn("chrome_profiles", api.read_config(self.home))
        self.assertEqual(api.read_config(self.home)["aside_profiles"], {"team": self.OTHER, "default": self.PROFILE})
        back = self.command("setup", "--chrome-profile", "Default")
        self.assertEqual(back.returncode, 0, back.stderr)
        self.assertEqual(api.read_config(self.home)["chrome_profiles"], {"default": "Default"})
        released = self.command("setup", "--chrome-profile", "off", "--chromium", sys.executable)
        self.assertEqual(released.returncode, 0, released.stderr)
        self.assertNotIn("chrome_profiles", api.read_config(self.home))

    def test_saved_sessions_give_an_account_one_place_and_a_place_one_account(self):
        self.assertEqual(self.command("setup", "--chrome-profile", "Profile 7", *self.channel(1)).returncode, 0)
        path = self.home / api.CONFIG_NAME
        good = json.loads(path.read_text(encoding="utf-8"))
        for extra in ({"chrome_profiles": {"stranger": "Profile 7"}}, {"chrome_profiles": {"default": "Profile 0"}},
                      {"chrome_profiles": {"default": 7}}, {"chrome_profiles": ["Profile 7"]},
                      {"aside_profiles": {"default": self.PROFILE}}):
            with self.subTest(extra=extra):
                path.write_text(json.dumps({**good, **extra}), encoding="utf-8")
                with self.assertRaises(SystemExit):
                    api.read_config(self.home)
        path.write_text(json.dumps(good), encoding="utf-8")
        self.assertEqual(api.session_profiles(api.read_config(self.home)), {"default": ("chrome", "Profile 7")})

    def test_chrome_listing_reads_the_profiles_and_whether_each_takes_scripts(self):
        import browser_bridge
        root = self.chrome_root("Default", "Profile 2", "Profile 10", "System Profile")
        (root / "Profile 2" / "Preferences").write_text(json.dumps({"browser": {"allow_javascript_apple_events": True}}), encoding="utf-8")
        (root / "Profile 10" / "Preferences").write_text("not json", encoding="utf-8")
        state = {"profile": {"info_cache": {"Profile 10": {"name": "Ten"}, "Default": {"name": "Person 1"},
                                             "Profile 2": {}, "System Profile": {"name": "System"}, "Profile 3": "junk"}}}
        (root / "Local State").write_text(json.dumps(state), encoding="utf-8")
        tools = {"command": sys.executable, "opener": sys.executable}
        with mock.patch.object(browser_bridge, "chrome_root", return_value=root):
            with mock.patch.object(browser_bridge, "chrome_tools", return_value=tools):
                self.assertEqual(api.chrome_listing(), [("Default", "Person 1", False), ("Profile 2", "Profile 2", True),
                                                        ("Profile 10", "Ten", False)])
                (root / "Local State").write_text("not json", encoding="utf-8")
                self.assertEqual(api.chrome_listing(), [])
            (root / "Local State").write_text(json.dumps(state), encoding="utf-8")
            # Elsewhere than on a Mac there is no way to reach Chrome, so nothing is offered.
            with mock.patch.object(browser_bridge, "chrome_tools", return_value=None):
                self.assertEqual(api.chrome_listing(), [])

    def test_a_chrome_profile_that_takes_no_scripts_yet_is_offered_on_a_second_list(self):
        asked = []

        def pick(title, options):
            asked.append([value for value, _ in options])
            return options[-1][0] if len(asked) == 1 else options[0][0]

        chrome = [("Default", "Person 1", False), ("Profile 7", "Me", True), ("Profile 9", "Taken", True)]
        with mock.patch.object(api, "aside_listing", return_value=[]), \
                mock.patch.object(api, "chrome_listing", return_value=chrome), \
                mock.patch.object(api, "session_states", return_value={("chrome", "Profile 7"): "ready"}) as looked, \
                mock.patch.object(api, "choose", side_effect=pick), redirect_stdout(io.StringIO()):
            chosen = api.choose_session("default", {"team": ("chrome", "Profile 9")})
        # Only a profile that takes scripts is opened to look, and never one another account uses.
        looked.assert_called_once_with([("chrome", "Profile 7")])
        self.assertEqual(chosen, ("chrome", "Default"))
        self.assertEqual(asked[0][:2], [("chrome", "Profile 7"), None])
        self.assertEqual([value for value, _ in asked[0][2]], [("chrome", "Default")])
        self.assertEqual(asked[1], [("chrome", "Default")])

    def test_doctor_names_an_attached_chrome_profile_that_is_gone_or_takes_no_scripts(self):
        self.assertEqual(self.command("setup", "--chrome-profile", "Profile 7", *self.channel(1)).returncode, 0)

        def doctor(listing):
            output = io.StringIO()
            with mock.patch.dict(os.environ, self.env), redirect_stdout(output), \
                    mock.patch.object(api, "node_requirement"), \
                    mock.patch.object(api, "chrome_listing", return_value=listing):
                try:
                    api.main(["doctor"])
                except SystemExit as stopped:
                    return stopped.code, output.getvalue()
            return 0, output.getvalue()

        self.assertEqual(doctor([("Profile 7", "Me", True)])[0], 0)
        for listing in ([("Profile 7", "Me", False)], [("Profile 8", "Other", True)], []):
            with self.subTest(listing=listing):
                code, report = doctor(listing)
                self.assertEqual(code, 1)
                self.assertIn("[default]", report)

    def test_session_choice_never_offers_a_profile_another_account_uses(self):
        third = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
        offered = []

        def pick(_title, options):
            offered.append([value for value, _ in options])
            labels.extend(label for _, label in options)
            return options[0][0]

        labels = []
        # Aside lets two profiles carry one name. The owner must still be able to tell them apart.
        listing = [(self.PROFILE, "same name", True), (third, "same name", False), (self.OTHER, "same name", True)]
        with mock.patch.object(api, "aside_listing", return_value=listing), \
                mock.patch.object(api, "chrome_listing", return_value=[]), \
                mock.patch.object(api, "session_states", return_value={("aside", self.OTHER): "ready"}) as looked, \
                mock.patch.object(api, "choose", side_effect=pick), redirect_stdout(io.StringIO()):
            self.assertEqual(api.choose_session("team", {"default": ("aside", self.PROFILE)}), ("aside", self.OTHER))
        # A profile whose window is closed is listed but never opened to look.
        looked.assert_called_once_with([("aside", self.OTHER)])
        self.assertEqual(offered, [[("aside", self.OTHER), None, ("aside", third)]])
        self.assertEqual(len(set(labels)), len(labels))
        with mock.patch.object(api, "aside_listing", return_value=[]), \
                mock.patch.object(api, "chrome_listing", return_value=[]), mock.patch.object(api, "choose") as asked:
            self.assertEqual(api.choose_session("default", {"default": ("aside", self.PROFILE)}), ("aside", self.PROFILE))
            self.assertIsNone(api.choose_session("team", {"default": ("aside", self.PROFILE)}))
            asked.assert_not_called()

    @unittest.skipUnless(shutil.which("node"), "the Aside stand-in runs on Node")
    def test_aside_listing_reads_the_cli_and_survives_its_absence_or_nonsense(self):
        tool = self.home.parent / "aside"
        shutil.copyfile(ROOT / "tests" / "fake_aside.cjs", tool)
        tool.chmod(0o700)
        tool.with_name("aside.json").write_text(json.dumps({"profiles": [
            {"profileId": self.PROFILE, "label": "personal", "connected": True},
            {"profileId": self.OTHER, "connected": False},
            {"profileId": "Default", "label": "not an Aside ID", "connected": True}, "junk"]}), encoding="utf-8")
        if os.name == "nt":
            tool = tool.with_suffix(".cmd")
            tool.write_text('@node.exe "%~dp0aside" %*\n', encoding="ascii")
        for command, expected in ((str(tool), [(self.PROFILE, "personal", True), (self.OTHER, self.OTHER[:8], False)]),
                                  (None, []), (sys.executable, [])):
            with self.subTest(command=command), mock.patch.object(api.host_os, "find_aside", return_value=command):
                self.assertEqual(api.aside_listing(), expected)

    def test_changing_how_an_account_signs_in_waits_for_its_queued_work(self):
        self.assertEqual(self.command("setup", "--aside-profile", self.PROFILE, *self.channel(1)).returncode, 0)
        db = Ledger(self.home / "jobs.sqlite3", browser_binding="a" * 64)
        if hasattr(db, "set_plan_consent"):
            db.set_plan_consent(True)
        job = db.submit("queued", {"model": MODEL, "prompt": "fixture"})[0]
        saved = (self.home / api.CONFIG_NAME).read_bytes()
        for change in (["--aside-profile", self.OTHER], ["--aside-profile", "off", "--chromium", sys.executable]):
            with self.subTest(change=change):
                refused = self.command("setup", *change)
                self.assertNotEqual(refused.returncode, 0)
                self.assertNotIn("Traceback", refused.stderr)
                self.assertEqual((self.home / api.CONFIG_NAME).read_bytes(), saved)
        db.cancel(job["id"])
        moved = self.command("setup", "--aside-profile", self.OTHER)
        self.assertEqual(moved.returncode, 0, moved.stderr)
        self.assertEqual(api.read_config(self.home)["aside_profiles"], {"default": self.OTHER})

    def test_doctor_names_an_attached_profile_whose_window_is_closed_or_gone(self):
        self.assertEqual(self.command("setup", "--aside-profile", self.PROFILE, *self.channel(1)).returncode, 0)

        def doctor(listing):
            output = io.StringIO()
            with mock.patch.dict(os.environ, self.env), redirect_stdout(output), \
                    mock.patch.object(api, "node_requirement"), \
                    mock.patch.object(api, "aside_listing", return_value=listing):
                try:
                    api.main(["doctor"])
                except SystemExit as stopped:
                    return stopped.code, output.getvalue()
            return 0, output.getvalue()

        self.assertEqual(doctor([(self.PROFILE, "personal", True)])[0], 0)
        for listing in ([(self.PROFILE, "personal", False)], [(self.OTHER, "another", True)], []):
            with self.subTest(listing=listing):
                code, report = doctor(listing)
                self.assertEqual(code, 1)
                self.assertIn("[default]", report)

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
        support.assert_private(self, self.home / api.CONFIG_NAME)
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
        api.host_os.private_directory(self.home)
        config = {"schema": 1, "provider": MODEL, "backend": "connector"}
        api.write_config(self.home, config)
        path = self.home / api.CONFIG_NAME
        support.expose(path)
        with self.assertRaises(SystemExit):
            api.read_config(self.home)
        support.close_off(path)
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
                mock.patch.object(api.host_os, "on_stop"), mock.patch.object(api.host_os, "wait_for_stop", exercise), \
                mock.patch.object(server, "time", wraps=time) as clock, \
                mock.patch.object(BrowserRunner, "start", register), \
                mock.patch.object(BrowserBridge, "status", return_value={"ready":True, "code":"ready"}), \
                mock.patch.object(BrowserBridge, "ask", return_value=("completed", "done")) as ask:
            os.environ.pop(MODEL.upper() + "_OWNER_KEY", None)
            # Muse checks its optional device between waits.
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
        key = (self.home / "owner.key").read_text(encoding="utf-8").strip()
        process = subprocess.Popen([sys.executable, "-B", str(ENTRY), "serve"], cwd=ROOT, env=self.env,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8",
                                   creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0)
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
            process.send_signal(signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGTERM)
            stdout, stderr = process.communicate(timeout=5)
        self.assertEqual(process.returncode, 0, stderr)
        self.assertNotIn("Traceback", stderr)

    def test_browser_mode_rejects_workspace_and_mixed_flags_before_launch(self):
        self.command("setup", "--backend", "connector")
        commands = [
            ["serve", "--api-product", "--browser-chromium", sys.executable, "--omp-profile"],
            ["serve", "--browser-headless"],
            ["serve", "--browser-attached"],
            ["serve", "--api-product", "--browser-attached", "--omp-profile"],
        ]
        for values in commands:
            with self.subTest(values=values):
                result = subprocess.run([sys.executable, "-B", str(ROOT / "server.py"), *values],
                                        cwd=ROOT, env=self.env, encoding="utf-8", capture_output=True, timeout=5)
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
