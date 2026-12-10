"""Offline device tests. Every launched executable is a temporary stub."""

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

import gadget


SID = "79f8efda-2526-4db7-bdc9-d82f74128ac8"


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux device adapter")
class GadgetTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "fake gadget"
        self.binary = str(self.path)

    def stub(self, body):
        self.path.write_text(f"#!{sys.executable} -IB\n" + textwrap.dedent(body),
                             encoding="utf-8")
        self.path.chmod(0o700)

    def test_one_text_argument_with_clean_environment(self):
        import pwd

        self.stub("""
            import json, os, sys
            print(json.dumps([sys.argv[1:], sorted(os.environ), os.getenv('HOME'),
                              os.getcwd(), os.readlink('/proc/self/fd/0'),
                              os.readlink('/proc/self/fd/2'), os.getsid(0) == os.getpid()]))
        """)
        message = "--debug '단어' \n$(echo bad) ; $HOME"
        with patch.dict(os.environ, {"HOME": "/wrong", "SECRET": "fake"}, clear=True):
            state, output = gadget.ask(self.binary, SID, message, 600)
        self.assertEqual(state, "completed")
        self.assertEqual(json.loads(output), [
            ["send-user-msg", "--session-id", SID, "--wait", "600",
             "Return a text answer only. Do not use external services or take actions.\n" + message],
            ["HOME", "LC_ALL", "PATH"], pwd.getpwuid(os.geteuid()).pw_dir,
            "/", "/dev/null", "/dev/null", True,
        ])

    def test_rejects_invalid_inputs_without_launch(self):
        self.stub("print('unused')")
        with patch("gadget.subprocess.Popen") as launch:
            for path in ("", "relative", "/", self.binary + "\0", self.binary + ".missing"):
                self.assertEqual(gadget.ask(path, SID, "hello", 1), ("failed", None))
            for sid in (None, "not-uuid", SID.upper(), SID.replace("-4db7-", "-1db7-"),
                        SID.replace("-bdc9-", "-5dc9-")):
                self.assertEqual(gadget.ask(self.binary, sid, "hello", 1), ("failed", None))
            for wait in (True, 1.0, "1", 0, 601):
                self.assertEqual(gadget.ask(self.binary, SID, "hello", wait), ("failed", None))
            for text in (None, "", "  \t", "x\0y", "\ud800", "한" * 16385, "x" * 49153):
                self.assertEqual(gadget.ask(self.binary, SID, text, 1), ("failed", None))
            self.path.chmod(0o600)
            self.assertEqual(gadget.ask(self.binary, SID, "hello", 1), ("failed", None))
            launch.assert_not_called()

    def test_launch_error_is_definite_failure(self):
        self.stub("print('unused')")
        with patch("gadget.subprocess.Popen", side_effect=OSError) as launch:
            self.assertEqual(gadget.ask(self.binary, SID, "hi", 1), ("failed", None))
            launch.assert_called_once()

    def test_inclusive_byte_limits_and_whitespace_preservation(self):
        self.stub("""
            import sys
            assert sys.argv[-1].endswith('한' * 16384)
            sys.stdout.buffer.write(('한' * 21845 + '\\n').encode('utf-8'))
        """)
        self.assertEqual(gadget.ask(self.binary, SID, "한" * 16384, 1),
                         ("completed", "한" * 21845 + "\n"))

    def test_ambiguous_outputs_suppressed_without_retry(self):
        for code in ("raise SystemExit(0)", "print('  ')", "os.write(1, b'\\xff')",
                     "print('partial'); raise SystemExit(3)",
                     "print('error'); raise SystemExit(1)",
                     "os.write(1, b'x' * 65537)"):
            with self.subTest(code=code):
                self.stub("import os\n" + code)
                with patch("gadget.subprocess.Popen", wraps=subprocess.Popen) as launch:
                    self.assertEqual(gadget.ask(self.binary, SID, "hi", 1), ("uncertain", None))
                    launch.assert_called_once()

    def test_watchdog_stops_and_reaps_with_or_without_open_pipe(self):
        for close in (False, True):
            with self.subTest(close=close):
                self.stub(f"""
                    import os, time
                    os.write(1, b'partial')
                    if {close}:
                        os.close(1)
                    time.sleep(5)
                """)
                children = []
                launch = subprocess.Popen

                def record(*args, **kwargs):
                    children.append(launch(*args, **kwargs))
                    return children[-1]

                with patch("gadget.GRACE_SECONDS", 0), patch("gadget.subprocess.Popen", record):
                    self.assertEqual(gadget.ask(self.binary, SID, "hi", 1), ("uncertain", None))
                self.assertEqual([p.returncode for p in children], [-signal.SIGKILL])
