"""Offline transport contract tests. No account, provider request or browser login."""
import json
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch

from browser_bridge import BrowserBridge, BrowserError, MAX_ENVELOPE, chrome_tools, provider_url


class BrowserBridgeTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(prefix="twoapi-bridge-")
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name).resolve()

    def bridge(self, **kwargs):
        bridge = BrowserBridge("musemation", self.home, sys.executable, **kwargs)
        self.addCleanup(bridge.close)
        return bridge

    def test_provider_url_is_pinned_and_canonical(self):
        self.assertEqual(provider_url("musemation", "https://MUSE.ai:443/thread/new/"),
                         "https://muse.ai/thread/new")
        self.assertEqual(provider_url("duetomation", "https://claude.ai/duet/chan_12345678"),
                         "https://claude.ai/duet/chan_12345678")
        for url in ("http://muse.ai/thread/new", "https://muse.ai.evil.invalid/thread/new",
                    "https://owner@muse.ai/thread/new", "https://muse.ai/thread/new?secret=x",
                    "https://muse.ai/thread/previous", "https://claude.ai/duet"):
            with self.subTest(url=url), self.assertRaises(BrowserError):
                provider_url("musemation", url)

    def test_dedicated_profile_owner_permissions_and_exclusive_lock(self):
        first = self.bridge()
        first._prepare()
        self.assertEqual(first.profile_path, self.home / "browser" / "musemation")
        for folder in (first.profile, first.receipts):
            self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
        marker = first.profile / "bridge-profile.json"
        self.assertEqual(marker.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(marker.read_text())["provider"], "musemation")
        second = self.bridge()
        with self.assertRaisesRegex(BrowserError, "browser_profile_busy"):
            second._prepare()
        first.close()
        second._prepare()

    def test_named_profiles_have_separate_locks_and_receipts(self):
        for provider in ("duetomation", "musemation"):
            with self.subTest(provider=provider):
                with BrowserBridge(provider, self.home, sys.executable) as first, \
                        BrowserBridge(provider, self.home, sys.executable, account="team-a") as named:
                    first._prepare()
                    named._prepare()
                    self.assertNotEqual(first.profile_path, named.profile_path)
                    self.assertNotEqual(first.receipts, named.receipts)
                    self.assertEqual(named.profile.stat().st_mode & 0o777, 0o700)
                    with BrowserBridge(provider, self.home, sys.executable, account="team-a") as duplicate:
                        with self.assertRaisesRegex(BrowserError, "browser_profile_busy"):
                            duplicate._prepare()
                with self.assertRaisesRegex(BrowserError, "invalid_account"):
                    BrowserBridge(provider, self.home, sys.executable, account="../default")

    ASIDE = "11111111-2222-4333-8444-555555555555"

    def aside(self, **script):
        """A scripted stand-in for the Aside CLI, as an executable in a private directory."""
        folder = TemporaryDirectory(prefix="twoapi-aside-")
        self.addCleanup(folder.cleanup)
        tool = Path(folder.name).resolve() / "aside"
        shutil.copyfile(Path(__file__).with_name("fake_aside.cjs"), tool)
        tool.chmod(0o700)
        tool.with_name("aside.json").write_text(json.dumps(script))
        return tool

    def attached(self, tool):
        with patch("browser_bridge.aside_command", return_value=tool and str(tool)):
            bridge = BrowserBridge("musemation", self.home, None, aside=self.ASIDE)
        self.addCleanup(bridge.close)
        return bridge

    def test_attached_aside_profile_is_validated_before_anything_is_created(self):
        with self.assertRaisesRegex(BrowserError, "aside_missing"):
            self.attached(None)
        with patch("browser_bridge.aside_command", return_value=sys.executable):
            for refused in ("Default", "AAAAAAAA-BBBB-4CCC-8DDD-EEEEEEEEEEEE", "", 7):
                with self.subTest(profile=refused), self.assertRaisesRegex(BrowserError, "aside_profile_refused"):
                    BrowserBridge("musemation", self.home, None, aside=refused)
        self.assertFalse((self.home / "browser").exists())

    def test_attached_aside_profile_keeps_receipts_and_the_account_lock_without_a_profile(self):
        attached = self.attached(sys.executable)
        attached._prepare()
        self.assertFalse(attached.profile_path.exists())
        self.assertEqual(attached.receipts.stat().st_mode & 0o777, 0o700)
        # One account has one sender, whichever session it uses.
        with self.assertRaisesRegex(BrowserError, "browser_profile_busy"):
            self.bridge()._prepare()
        attached.close()
        self.bridge()._prepare()

    @unittest.skipUnless(shutil.which("node"), "Node is only required for browser transport")
    def test_attached_aside_profile_is_worked_through_the_real_driver(self):
        page = {"pageFacts": {"href": None, "ready": True, "draft": False, "login": False,
                              "challenge": False, "quota": False},
                "museSnapshot": {"href": None, "generating": False, "approval": False}}
        tool = self.aside(profiles=[{"profileId": self.ASIDE, "label": "personal", "connected": True}], page=page)
        bridge = self.attached(tool)
        state = bridge.status()
        self.assertEqual((state["code"], state["ready"]), ("ready", True))
        self.assertTrue(bridge.show("Sign in here."))
        bridge.close()
        self.assertFalse(bridge.show())
        # Aside keeps a tab nobody closed, so the tab goes before the process does.
        asked = [json.loads(line) for line in tool.with_name("aside.log").read_text().splitlines()]
        self.assertEqual([row for row in asked if row["op"] not in ("evaluate", "exit")],
                         [{"op": "session", "profile": self.ASIDE},
                          {"op": "openTab", "url": "https://muse.ai/thread/new"},
                          {"op": "handOff", "reason": "Sign in here."}, {"op": "closeTab"}])
        self.assertFalse(bridge.profile_path.exists())

    @unittest.skipUnless(shutil.which("node"), "Node is only required for browser transport")
    def test_attached_aside_profile_with_a_closed_window_names_the_cause(self):
        tool = self.aside(profiles=[{"profileId": self.ASIDE, "label": "personal", "connected": False}])
        state = self.attached(tool).status()
        self.assertEqual((state["code"], state["ready"]), ("aside_profile_disconnected", False))

    def chrome(self, **script):
        """Scripted stand-ins for osascript, open and the Chrome they reach, and a Chrome profile folder."""
        folder = TemporaryDirectory(prefix="twoapi-chrome-")
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        for name in ("osascript", "open"):
            shutil.copyfile(Path(__file__).with_name("fake_osascript.cjs"), root / name)
            (root / name).chmod(0o700)
        (root / "chrome.json").write_text(json.dumps(script))
        (root / "profiles" / "Profile 7").mkdir(parents=True)
        (root / "profiles" / "Profile 7" / "Preferences").write_text("{}")
        return root

    def chrome_attached(self, root, profile="Profile 7", **kwargs):
        tools = {"command": str(root / "osascript"), "opener": str(root / "open")}
        with patch("browser_bridge.chrome_tools", return_value=tools), \
                patch("browser_bridge.chrome_root", return_value=root / "profiles"):
            bridge = BrowserBridge("musemation", self.home, None, chrome=profile, **kwargs)
        self.addCleanup(bridge.close)
        return bridge

    def test_attached_chrome_profile_is_validated_before_anything_is_created(self):
        root = self.chrome()
        for refused in ("Profile 0", "../Default", "Guest Profile", "", 7):
            with self.subTest(profile=refused), self.assertRaisesRegex(BrowserError, "chrome_profile_refused"):
                self.chrome_attached(root, refused)
        # Chrome makes a profile of a name it does not know, so a name without one is refused here.
        with self.assertRaisesRegex(BrowserError, "chrome_profile_missing"):
            self.chrome_attached(root, "Profile 8")
        with self.assertRaisesRegex(BrowserError, "browser_session_refused"):
            self.chrome_attached(root, aside=self.ASIDE)
        with patch("browser_bridge.chrome_tools", return_value=None), \
                self.assertRaisesRegex(BrowserError, "chrome_session_unsupported"):
            BrowserBridge("musemation", self.home, None, chrome="Profile 7")
        with patch.object(sys, "platform", "linux"):
            self.assertIsNone(chrome_tools())
        self.assertFalse((self.home / "browser").exists())

    @unittest.skipUnless(shutil.which("node"), "Node is only required for browser transport")
    def test_attached_chrome_profile_is_worked_through_the_real_driver(self):
        page = {"pageFacts": {"href": None, "ready": True, "draft": False, "login": False,
                              "challenge": False, "quota": False},
                "museSnapshot": {"href": None, "generating": False, "approval": False}}
        root = self.chrome(page=page)
        bridge = self.chrome_attached(root)
        self.assertEqual(bridge.attached, ("chrome", "Profile 7"))
        state = bridge.status()
        self.assertEqual((state["code"], state["ready"]), ("ready", True))
        self.assertTrue(bridge.show())
        bridge.close()
        # Chrome keeps a window nobody closed, so the tab goes before the process does.
        asked = [json.loads(line) for line in (root / "chrome.log").read_text().splitlines()]
        steps = [row["op"] for row in asked if row["op"] not in ("evaluate", "look")]
        # The helper and the window are started side by side. What follows them has one order.
        self.assertEqual((sorted(steps[:2]), steps[2:]),
                         (["open", "session"], ["replace", "commit", "front", "activate", "close", "exit"]))
        self.assertIn("--profile-directory=Profile 7", next(row for row in asked if row["op"] == "open")["args"])
        self.assertEqual(json.loads((root / "chrome.windows").read_text()), [])
        self.assertFalse(bridge.profile_path.exists())
        self.assertEqual(bridge.receipts.stat().st_mode & 0o777, 0o700)

    @unittest.skipUnless(shutil.which("node"), "Node is only required for browser transport")
    def test_a_chrome_window_that_shows_nowhere_is_put_in_sight_only_when_asked(self):
        page = {"pageFacts": {"href": None, "ready": True, "draft": False, "login": False,
                              "challenge": False, "quota": False},
                "museSnapshot": {"href": None, "generating": False, "approval": False}}
        root = self.chrome(page=page, front="com.apple.Terminal", hidden="covered")
        theirs = {"id": "77", "tab": "1077", "url": "https://mail.example/inbox"}
        (root / "chrome.windows").write_text(json.dumps([theirs]))
        bridge = self.chrome_attached(root)
        order = lambda: [row["id"] for row in json.loads((root / "chrome.windows").read_text())]
        state = bridge.status()
        self.assertEqual((state["code"], state["ready"], state["restart_required"]), ("browser_window_hidden", False, False))
        self.assertEqual(order()[0], "77")
        state = bridge.sight()
        self.assertEqual((state["code"], state["ready"]), ("ready", True))
        self.assertEqual(order()[1], "77")
        self.assertEqual((root / "chrome.front").read_text(), "com.apple.Terminal")
        # No turn followed, and the next look puts the window back under its owner's.
        self.assertEqual(bridge.status()["code"], "browser_window_hidden")
        self.assertEqual(order()[0], "77")

    @unittest.skipUnless(shutil.which("node"), "Node is only required for browser transport")
    def test_setup_reads_a_chrome_profile_whose_window_opened_behind_another(self):
        import api_product
        page = {"pageFacts": {"href": None, "ready": True, "draft": False, "login": False,
                              "challenge": False, "quota": False},
                "museSnapshot": {"href": None, "generating": False, "approval": False}}
        root = self.chrome(page=page, front="com.apple.Terminal", hidden="covered")
        theirs = [{"id": "77", "tab": "1077", "url": "https://mail.example/inbox"}]
        (root / "chrome.windows").write_text(json.dumps(theirs))
        tools = {"command": str(root / "osascript"), "opener": str(root / "open")}
        with patch("browser_bridge.chrome_tools", return_value=tools), \
                patch("browser_bridge.chrome_root", return_value=root / "profiles"), \
                patch.object(api_product, "MODEL", "musemation"):
            states = api_product.session_states([("chrome", "Profile 7")])
        self.assertEqual(states, {("chrome", "Profile 7"): "ready"})
        # The look is over: its window is closed and the terminal never left the front.
        self.assertEqual(json.loads((root / "chrome.windows").read_text()), theirs)
        self.assertEqual((root / "chrome.front").read_text(), "com.apple.Terminal")

    @unittest.skipUnless(shutil.which("node"), "Node is only required for browser transport")
    def test_attached_chrome_profile_that_takes_no_scripts_names_the_cause_and_stays_open(self):
        root = self.chrome(scripting=False)
        state = self.chrome_attached(root).status()
        self.assertEqual((state["code"], state["ready"], state["restart_required"]), ("chrome_scripting_off", False, False))
        self.assertEqual(len(json.loads((root / "chrome.windows").read_text())), 1)

    def test_existing_unmarked_profile_is_not_adopted(self):
        bridge = self.bridge()
        bridge.profile_path.mkdir(parents=True, mode=0o700)
        bridge.profile_path.parent.chmod(0o700)
        (bridge.profile_path / "existing-browser-data").write_text("fixture")
        with self.assertRaisesRegex(BrowserError, "browser_profile_refused"):
            bridge._prepare()

    def test_symlinked_home_is_refused(self):
        actual = self.home / "actual"
        actual.mkdir(mode=0o700)
        alias = self.home / "alias"
        alias.symlink_to(actual, target_is_directory=True)
        bridge = BrowserBridge("muse", alias, sys.executable)
        self.addCleanup(bridge.close)
        with self.assertRaisesRegex(BrowserError, "browser_directory_refused"):
            bridge._prepare()

    def test_utf8_envelope_boundary_and_bad_unicode(self):
        bridge = self.bridge()
        prompt = "한" * (MAX_ENVELOPE // 3)
        with patch.object(bridge, "_start"), patch.object(bridge, "_rpc", return_value={"outcome": "completed", "output": "답"}) as rpc:
            self.assertEqual(bridge.ask("job", prompt, 3), ("completed", "답"))
            self.assertEqual(rpc.call_args.args[1]["prompt"], prompt)
            self.assertEqual(bridge.ask("oversize", prompt + "a", 3), ("failed", None))
            self.assertEqual(bridge.ask("surrogate", "\ud800", 3), ("failed", None))
            self.assertEqual(rpc.call_count, 1)
        with patch.object(bridge, "_start"), patch.object(bridge, "_rpc", return_value={"outcome": "completed", "output": "\ud800"}):
            self.assertEqual(bridge.ask("job2", "prompt", 3), ("uncertain", None))

    def test_cancel_before_dispatch_and_concurrent_turn(self):
        bridge = self.bridge()
        cancelled = threading.Event(); cancelled.set()
        with patch.object(bridge, "_start") as start:
            self.assertEqual(bridge.ask("cancel", "prompt", 3, cancelled), ("failed", None))
            bridge._turn.acquire()
            try:
                self.assertEqual(bridge.ask("busy", "prompt", 3), ("failed", None))
                self.assertEqual(bridge.restart()["code"], "browser_busy")
            finally:
                bridge._turn.release()
            start.assert_not_called()

    def test_rpc_deadline_covers_a_full_stdin_pipe(self):
        bridge = self.bridge()
        process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, start_new_session=True)
        bridge._process = process
        os.set_blocking(process.stdin.fileno(), False)
        start = time.monotonic()
        with self.assertRaisesRegex(BrowserError, "browser_request_interrupted"):
            bridge._rpc("ask", {"prompt": "😀" * (MAX_ENVELOPE // 4)}, .15)
        self.assertLess(time.monotonic() - start, 1)
        self.assertIsNotNone(process.poll())
        self.assertTrue(bridge.status()["restart_required"])

    def test_start_initialization_is_serialized(self):
        bridge = self.bridge()
        entered, proceed = threading.Event(), threading.Event()
        order = []
        def initialize():
            order.append("enter")
            entered.set()
            proceed.wait(2)
            order.append("leave")
        with patch.object(bridge, "_start_locked", side_effect=initialize):
            one = threading.Thread(target=bridge._start)
            two = threading.Thread(target=bridge._start)
            one.start(); self.assertTrue(entered.wait(1)); two.start()
            time.sleep(.05)
            self.assertEqual(order, ["enter"])
            proceed.set(); one.join(2); two.join(2)
            self.assertEqual(order, ["enter", "leave", "enter", "leave"])

    def test_restart_preserves_receipts_and_old_reader_cannot_close_new_process(self):
        bridge = self.bridge()
        bridge._prepare()
        receipt = bridge.receipts / "fixture.json"
        receipt.write_text('{"phase":"click_started"}')
        bridge.close()
        with patch.object(bridge, "_start_locked") as start, patch.object(bridge, "_rpc", return_value={"ready": True}):
            self.assertTrue(bridge.restart()["ready"])
            start.assert_called_once()
        self.assertEqual(json.loads(receipt.read_text())["phase"], "click_started")
        bridge.close(_expected=object())
        self.assertFalse(bridge._closed)

    @unittest.skipUnless(sys.platform.startswith("linux"), "process-group fixture uses Linux /proc")
    def test_supervisor_reaps_descendants_after_driver_crash_and_retains_lock(self):
        # The fake driver starts an inert descendant and then crashes. The
        # supervisor keeps the flock until every owned process is terminated.
        bridge = self.bridge()
        bridge._prepare()
        fake = self.home / "crashing_driver.py"
        fake.write_text("import os, subprocess, sys, time\n"
                        "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)'])\n"
                        "print(p.pid,flush=True)\n"
                        "time.sleep(.1)\n"
                        "os._exit(9)\n")
        import browser_bridge
        supervisor = subprocess.Popen([sys.executable, str(Path(browser_bridge.__file__).absolute()),
                                       "--browser-supervise", sys.executable, str(fake)],
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL, start_new_session=True,
                                      pass_fds=(bridge._lockfile.fileno(),))
        self.addCleanup(lambda: supervisor.poll() is None and os.killpg(supervisor.pid, signal.SIGKILL))
        descendant = int(supervisor.stdout.readline())
        # Release only this process's reference: inherited flock must remain.
        bridge._lockfile.close(); bridge._lockfile = None
        second = self.bridge()
        with self.assertRaisesRegex(BrowserError, "browser_profile_busy"):
            second._prepare()
        supervisor.wait(timeout=3)
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            stat_path = Path("/proc") / str(descendant) / "stat"
            if not stat_path.exists() or stat_path.read_text().split(") ", 1)[1].startswith("Z "):
                break
            time.sleep(.02)
        else:
            self.fail("owned descendant survived driver crash")
        second._prepare()
        supervisor.stdin.close(); supervisor.stdout.close()

    @unittest.skipUnless(os.environ.get("TWOAPI_TEST_CHROMIUM") and shutil.which("node") and shutil.which("ps"),
                         "set TWOAPI_TEST_CHROMIUM for the isolated native process cleanup fixture")
    def test_native_chromium_crash_cleanup_and_same_profile_reopen(self):
        import browser_bridge
        bridge = self.bridge()
        bridge._prepare()
        driver_module = Path(browser_bridge.__file__).with_name("browser_driver.mjs").resolve().as_uri()
        native_script = self.home / "native_fixture.mjs"
        config = {"profile": str(bridge.profile_path), "chromium": os.environ["TWOAPI_TEST_CHROMIUM"], "headless": True}
        native_script.write_text("import {CdpPipe,Page} from " + json.dumps(driver_module) + ";\n"
                                 "const pipe=CdpPipe.launch(" + json.dumps(config) + ","
                                 "['--host-resolver-rules=MAP * ~NOTFOUND','--proxy-server=http://127.0.0.1:9']);\n"
                                 "const page=await Page.create(pipe);\n"
                                 "await page.navigate('data:text/html,<p>offline process fixture</p>');\n"
                                 "console.log(JSON.stringify({driver:process.pid,chromium:pipe.child.pid}));\n"
                                 "process.stdin.resume();\n")

        def launch(owner):
            proc = subprocess.Popen([sys.executable, str(Path(browser_bridge.__file__).absolute()),
                                     "--browser-supervise", shutil.which("node"), str(native_script)],
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, start_new_session=True,
                                    pass_fds=(owner._lockfile.fileno(),))
            def cleanup():
                if proc.poll() is None:
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=3)
                proc.stdin.close(); proc.stdout.close()
            self.addCleanup(cleanup)
            self.assertTrue(select.select([proc.stdout], [], [], 10)[0], "native fixture startup timed out")
            line = proc.stdout.readline()
            self.assertTrue(line, "native fixture could not start Chromium with its default sandbox")
            return proc, json.loads(line)

        def assert_group_stopped(group):
            rows = subprocess.run([shutil.which("ps"), "-axo", "pid=,pgid=,stat="],
                                  capture_output=True, text=True, timeout=5, check=True).stdout.splitlines()
            # A killed process may still be on its way out when the leader has gone: macOS marks it E.
            live = [row.strip() for row in rows if len(row.split()) == 3 and row.split()[1] == str(group)
                    and not row.split()[2].startswith("Z") and "E" not in row.split()[2]]
            self.assertEqual(live, [], "owned Chromium process group survived cleanup")

        first, pids = launch(bridge)
        bridge._lockfile.close(); bridge._lockfile = None
        second = self.bridge()
        with self.assertRaisesRegex(BrowserError, "browser_profile_busy"):
            second._prepare()
        os.kill(pids["driver"], signal.SIGKILL)
        first.wait(timeout=4)
        assert_group_stopped(first.pid)
        second._prepare()
        reopened, _ = launch(second)
        os.killpg(reopened.pid, signal.SIGTERM)
        reopened.wait(timeout=4)
        assert_group_stopped(reopened.pid)


if __name__ == "__main__":
    unittest.main()
