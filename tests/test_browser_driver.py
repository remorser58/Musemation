"""Run the browser protocol/DOM fixtures alongside the Python tests."""
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import host_os

NODE = host_os.which("node.exe" if os.name == "nt" else "node")


class BrowserDriverTests(unittest.TestCase):
    @unittest.skipUnless(NODE, "Node is only required for browser transport")
    def test_offline_driver_contracts(self):
        version = subprocess.run([NODE, "--version"], capture_output=True, encoding="utf-8", timeout=5)
        if int(version.stdout.strip().lstrip("v").split(".")[0]) < 22:
            self.skipTest("browser transport requires Node >= 22")
        root = Path(__file__).resolve().parents[1]
        # The Tree supervisor reports its own exit, so record Node's exit separately.
        # Keep stderr with the TAP output, including on a timeout or a startup error.
        run = ("from pathlib import Path\nimport subprocess, sys\n"
               "code = subprocess.call(sys.argv[2:], stderr=subprocess.STDOUT)\n"
               "Path(sys.argv[1]).write_text(str(code), encoding='ascii')\n")
        with TemporaryDirectory() as temp:
            home = Path(temp) / "driver"
            host_os.private_directory(home)
            status = home / "status"
            argv = [sys.executable, "-c", run, str(status), NODE, "--test", "--test-reporter=tap",
                    "tests/browser_driver.test.mjs"]
            with host_os.Lock(home / "test.lock") as lock, host_os.Tree(
                    argv, lock, cwd=root, env={**os.environ, "TWOAPI_PYTHON": sys.executable}) as process:
                try:
                    output, _ = process.communicate(timeout=60)
                except subprocess.TimeoutExpired as exc:
                    process.stop(idle=False)
                    output, _ = process.communicate(timeout=3)
                    partial = (output or exc.stdout or b"").decode("utf-8", errors="replace")
                    self.fail("Browser fixture exceeded its 60-second deadline.\n" + partial[-30000:])
                finally:
                    process.stop(idle=False)
            report = output.decode("utf-8", errors="replace")
            self.assertTrue(status.is_file(), report)
            self.assertEqual(status.read_text(encoding="ascii"), "0", report)


if __name__ == "__main__":
    unittest.main()
