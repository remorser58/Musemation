"""What the offline tests need from the system they run on. The same file in the five gateways."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import host_os  # noqa: E402

EVERYONE = "*S-1-1-0"


def expose(path):
    """Let every account of the computer read a file or a folder."""
    if os.name == "nt":
        subprocess.run(["icacls", str(path), "/grant", EVERYONE + ":(R)"], check=True, capture_output=True)
    else:
        os.chmod(path, os.stat(path).st_mode | 0o044)


def close_off(path):
    """Take back what expose() gave."""
    if os.name == "nt":
        subprocess.run(["icacls", str(path), "/remove:g", EVERYONE], check=True, capture_output=True)
    else:
        os.chmod(path, os.stat(path).st_mode & ~0o077)


def assert_private(test, path):
    """The file or folder is its owner's alone: 0600 or 0700 here, the access list on Windows."""
    if Path(path).is_dir():
        host_os.private_directory(path)
    else:
        host_os.check_private(path)
    if os.name != "nt":
        test.assertEqual(os.stat(path).st_mode & 0o777, 0o700 if Path(path).is_dir() else 0o600)


def link_folder(link, target):
    """A link to a folder that needs no special right: a junction on Windows."""
    if os.name == "nt":
        subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
    else:
        os.symlink(target, link, target_is_directory=True)


def until(ready, seconds=20):
    """Wait for something another process does. False when it does not happen in time."""
    end = time.monotonic() + seconds
    while not ready():
        if time.monotonic() >= end:
            return False
        time.sleep(.01)
    return True


def python(source, *arguments, **options):
    """Start Python source that can import host_os. Its standard streams are UTF-8 pipes."""
    env = {**os.environ, **options.pop("env", {}), "PYTHONPATH": str(Path(host_os.__file__).parent),
           "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.Popen([sys.executable, "-c", source, *map(str, arguments)], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, env=env, encoding="utf-8", **options)


# Python source for a process that is alive as long as the file it is given is locked. It ends with its input.
HOLDER = "import sys,host_os\nhold=host_os.Lock(sys.argv[1])\nprint('held',flush=True)\nsys.stdin.read()\n"


def shells():
    """The shells of this computer that a person types a command into, as argument lists."""
    if os.name != "nt":
        return [["/bin/sh", "-c"]]
    from shutil import which
    found = [["cmd", "/d", "/s", "/c"]]
    for name in ("powershell", "pwsh"):
        if which(name):
            # The child's own exit status and its UTF-8, which these shells otherwise replace or decode again.
            found.append([name, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command"])
    return found


def loads(text):
    return json.loads(text.strip().splitlines()[-1])
