"""Run the builtins-only browser protocol/DOM fixtures alongside Python tests."""
from pathlib import Path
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
        result = subprocess.run([shutil.which("node"), "--test", "tests/browser_driver.test.mjs"],
                                cwd=root, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
