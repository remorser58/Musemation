"""Run the builtins-only browser protocol/DOM fixtures alongside Python tests."""
from pathlib import Path
import os
import signal
import shutil
import subprocess
import unittest


class BrowserDriverTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node is only required for browser transport")
    def test_offline_driver_contracts(self):
        version = subprocess.run([shutil.which("node"), "--version"], capture_output=True, text=True, timeout=5)
        if int(version.stdout.strip().lstrip("v").split(".")[0]) < 22:
            self.skipTest("browser transport requires Node >= 22")
        root = Path(__file__).resolve().parents[1]
        with subprocess.Popen([shutil.which("node"), "--test", "--test-reporter=tap", "tests/browser_driver.test.mjs"],
                              cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, start_new_session=True) as process:
            try:
                output, _ = process.communicate(timeout=60)
            except subprocess.TimeoutExpired as exc:
                partial = exc.stdout or ""
                if isinstance(partial, bytes):
                    partial = partial.decode("utf-8", errors="replace")
                # Bound the fixture's whole process tree, not only Node's test
                # supervisor. Preserve TAP output so the stuck stage is visible.
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                    output, _ = process.communicate(timeout=2)
                except (OSError, subprocess.TimeoutExpired):
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    output, _ = process.communicate(timeout=3)
                self.fail("Browser fixture exceeded its 60-second deadline.\n" + (output or partial)[-30000:])
            self.assertEqual(process.returncode, 0, output)


if __name__ == "__main__":
    unittest.main()
