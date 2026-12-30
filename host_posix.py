"""The macOS and Linux side of host_os.py. Standard library only."""
import contextlib
import ctypes
import errno
import fcntl
import os
from pathlib import Path
import select
import shlex
import shutil
import signal
import socket
import stat as _mode
import subprocess
import sys
import threading
import time

__all__ = [
    "DETACH", "Lock", "NotPrivate", "OWN_SESSION", "O_DIRECTORY", "O_NOCTTY", "O_NOFOLLOW", "O_NONBLOCK", "Tree",
    "changeable", "check_private", "command", "copy_access", "create_private", "environment", "exclusive_port",
    "find_aside", "find_chromium", "folder_lock", "launcher", "link", "locked", "memory_writer", "mkdir", "on_stop", "open",
    "plain",
    "private_directory", "project_root", "read_private", "readable", "rename_new", "replace", "replace_file",
    "rmdir", "scandir", "stat", "sync_folder", "top", "unlink", "usable_name", "utf8_streams", "wait_for_stop",
    "which", "write_pipe",
]


class NotPrivate(Exception):
    """Someone else could open or replace a file or folder of ours. The text says what to do."""


# Names below an open folder. Here they are the functions of os itself, with its dir_fd arguments.
O_DIRECTORY, O_NOFOLLOW = os.O_DIRECTORY, os.O_NOFOLLOW
O_NONBLOCK, O_NOCTTY = os.O_NONBLOCK, os.O_NOCTTY
open, stat, scandir = os.open, os.stat, os.scandir
mkdir, rmdir, unlink = os.mkdir, os.rmdir, os.unlink
link, replace = os.link, os.replace


def top(path):
    """The top folder of an absolute path, opened, and the names from there to the path."""
    return os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW), [name for name in path.split("/") if name]


_RENAME = []


def rename_new(source, target, *, src_dir_fd, dst_dir_fd):
    """Rename in one step and never onto an existing name: renameatx_np or renameat2.

    NotImplementedError when the system or the filesystem has no such rename."""
    if not _RENAME:
        call = flag = None
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            call, flag = ((getattr(libc, "renameatx_np", None), 0x4) if sys.platform == "darwin" else
                          (getattr(libc, "renameat2", None), 0x1))  # RENAME_EXCL, RENAME_NOREPLACE
        except OSError:
            pass
        if call is not None:
            call.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
            call.restype = ctypes.c_int
        _RENAME.append((call, flag))
    call, flag = _RENAME[0]
    if call is None:
        raise NotImplementedError
    if call(src_dir_fd, os.fsencode(source), dst_dir_fd, os.fsencode(target), flag) != 0:
        code = ctypes.get_errno()
        if code in (errno.EEXIST, errno.ENOTEMPTY):
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), target)
        # On Linux EINVAL also says that the filesystem does not support the flag.
        if code in (errno.ENOSYS, errno.ENOTSUP) or code == errno.EINVAL and sys.platform != "darwin":
            raise NotImplementedError
        raise OSError(code, os.strerror(code))


@contextlib.contextmanager
def folder_lock(*folders):
    """Hold open folders for one change, against other gateways too. BlockingIOError when one is taken."""
    held = {}
    try:
        for folder in folders:
            info = os.fstat(folder)
            if (info.st_dev, info.st_ino) not in held:  # one folder opened twice is locked once
                fcntl.flock(folder, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held[info.st_dev, info.st_ino] = folder
        yield
    finally:
        for folder in held.values():
            fcntl.flock(folder, fcntl.LOCK_UN)


def sync_folder(folder):
    """Make changes to the names in a folder durable. folder is a path or an open folder."""
    if isinstance(folder, int):
        return os.fsync(folder)
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def changeable(info):
    """Whether the file tools may replace a file: this user's, writable by them and not executable."""
    return info.st_uid == os.geteuid() and not info.st_mode & 0o111 and bool(info.st_mode & _mode.S_IWUSR)


def copy_access(fd, name, info, *, dir_fd):
    """Give a new file the access of the one it replaces. info is None when it replaces nothing."""
    os.fchmod(fd, 0o600 if info is None else info.st_mode & 0o666)


def usable_name(name):
    """Whether the system lets a plain file have this name."""
    return True


def project_root(path):
    """An absolute path in its normal form, or None for a hidden, system or home folder."""
    if not os.path.isabs(path) or path.startswith("//") or "\x00" in path or ".." in path.split("/"):
        return None
    path = os.path.normpath(path)
    names = path.split("/")
    home = Path.home()
    if (path in ("/", "/tmp", "/home", "/Users")
            or any(base.is_relative_to(path) for base in (home, home.resolve()))
            or names[1] in {"dev", "sys", "proc", "etc", "run"} or any(name.startswith(".") for name in names)):
        return None
    return path


# Private state: folders of mode 0700 and files of mode 0600 that belong to this user.

def private_directory(path):
    """Make the folder when it is missing, then require that only its owner can open it."""
    Path(path).mkdir(mode=0o700, parents=True, exist_ok=True)
    info = os.lstat(path)
    if not _mode.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise NotPrivate("Use an owner-only directory with permissions 0700.")


def plain(path):
    """Whether no link lies on the way to an absolute path."""
    return Path(path).resolve() == Path(path)


def _require_private(path, info):
    if (not _mode.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
            or info.st_nlink != 1):
        raise NotPrivate(f"{path} must be your own regular file with permissions 0600 and no other name.")
    return info


def check_private(path):
    """The status of a file, when it is a regular one with a single name that only its owner can open."""
    return _require_private(path, os.lstat(path))


def read_private(path, limit):
    """The bytes and the status of a private file of at most limit bytes, never through a link."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = _require_private(path, os.fstat(fd))
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise NotPrivate(f"{path} is larger than {limit} bytes.")
    return data, info


def create_private(path):
    """A descriptor to write a new private file. FileExistsError when the name is taken."""
    return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)


def replace_file(source, target):
    """Put a finished file in the place of another in one step."""
    os.replace(source, target)


class Lock:
    """An exclusive lock on a private file, held until close(). BlockingIOError when it is taken."""

    def __init__(self, path):
        self._fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(self._fd)
            if not _mode.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
                raise NotPrivate(f"{path} must be your own regular file with no other name.")
            fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # Earlier releases created this empty file with the caller's umask.
            if info.st_mode & 0o077:
                os.fchmod(self._fd, 0o600)
        except BaseException:
            self.close()
            raise

    def fileno(self):
        return self._fd

    def close(self):
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def locked(path):
    """Whether a process holds the lock on an existing file."""
    try:
        Lock(path).close()
    except BlockingIOError:
        return True
    return False


# Processes.

# For a helper that must not get the signals of the terminal this program runs in.
OWN_SESSION = {"start_new_session": True}
# Starts the command that follows it outside the tree of the caller, with the caller's descriptor 3 as
# its input, and leaves it running. `&` hands it to the system once this shell is gone.
DETACH = ["/bin/sh", "-c", '"$@" <&3 3<&- &', "sh"]


class Tree(subprocess.Popen):
    """A helper and everything it starts. They end together, also when this program ends first.

    A supervisor from this file runs in between. It leads a session of its own and holds the lock until
    the last process is gone."""

    def __init__(self, argv, lock, *, cwd=None, env=None):
        super().__init__([sys.executable, os.path.abspath(__file__), "--supervise", *argv],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                         cwd=cwd, env=env, start_new_session=True, pass_fds=(lock.fileno(),))

    def stop(self, *, polite=False, idle=True):
        """End the tree. polite gives the helper time to tidy up after the end of its input. idle says
        that nothing is being written to that input."""
        if polite and self.poll() is None:
            with contextlib.suppress(OSError):
                self.stdin.close()
            with contextlib.suppress(subprocess.TimeoutExpired):
                self.wait(timeout=4)
        for name, seconds in ((signal.SIGTERM, 3), (signal.SIGKILL, 2)):
            if self.poll() is None:
                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                    os.killpg(self.pid, name)
                    self.wait(timeout=seconds)


def _supervise(argv):
    """Keep the process-group ID and the inherited lock alive while the tree is cleaned up.

    The helper and what it starts share this session. Even if the helper crashes, this leader lives long
    enough to end every descendant before it lets go of the lock. No signal goes to a reused ID."""
    if os.getsid(0) != os.getpid() or os.getpgrp() != os.getpid():
        return 2
    stopping = threading.Event()
    for name in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(name, lambda *_: stopping.set())
    try:
        process = subprocess.Popen(argv, stdin=None, stdout=None, stderr=subprocess.DEVNULL)
        while process.poll() is None and not stopping.wait(.05):
            pass
    finally:
        # Ignore our own TERM while the helper stops in order. The final group KILL includes this
        # still-live leader, so its ID cannot be reused between finding the group and signalling it.
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        os.killpg(os.getpid(), signal.SIGTERM)
        time.sleep(.2)
        os.killpg(os.getpid(), signal.SIGKILL)
    return 0


def readable(pipe, seconds):
    """Whether a pipe has bytes to read, or has ended, within the time."""
    return bool(select.select([pipe], [], [], seconds)[0])


def write_pipe(pipe, data, interrupted):
    """Write all of data. False as soon as interrupted() says to give up, which it is asked meanwhile."""
    fd = pipe.fileno()
    os.set_blocking(fd, False)
    sent = 0
    while sent < len(data):
        if interrupted():
            return False
        if select.select([], [fd], [], .1)[1]:
            with contextlib.suppress(BlockingIOError):
                sent += os.write(fd, data[sent:])
    return True


def environment(names):
    """The variables a helper needs, by name, from this program's own."""
    return {name: os.environ[name] for name in names if name in os.environ}


def on_stop(handler):
    """Call handler when this program is asked to end, or when its terminal is closed."""
    signal.signal(signal.SIGTERM, handler)
    signal.signal(signal.SIGHUP, handler)


def wait_for_stop():
    """Wait until a signal handler raises."""
    while True:
        signal.pause()


# The person's computer.

def utf8_streams():
    """Read and write UTF-8 on redirected standard streams. Python already does so here."""


def exclusive_port(sock):
    """Before bind: this listener owns its port, and may take over one it closed a moment ago."""
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)


def which(name, path=None):
    """Where a program is installed, or None."""
    return shutil.which(name, path=path)


def _executable(candidates):
    return next((str(Path(path).absolute()) for path in candidates
                 if path and os.path.isfile(path) and os.access(path, os.X_OK)), None)


def memory_writer(override):
    """Command for the optional conversation recorder. Look only in the owner's installation folder."""
    if override == "off":
        return None
    if override is not None and not os.path.isabs(override):
        raise ValueError("set OMATION_MEMORY_WRITER to an absolute path or off.")
    path = override or which("omation-memory", path=Path.home() / ".local" / "bin")
    return [path] if path else None


def find_aside():
    """The Aside CLI of this computer, or None: `aside` on PATH, else ~/.local/bin/aside."""
    return _executable((shutil.which("aside"), Path.home() / ".local" / "bin" / "aside"))


def find_chromium():
    """An installed Chromium or Google Chrome, or None."""
    return _executable((*map(shutil.which, ("chromium", "chromium-browser", "google-chrome",
                                            "google-chrome-stable")),
                        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                        "/Applications/Chromium.app/Contents/MacOS/Chromium"))


def command(*arguments):
    """The text of a command that runs a Python file of this program, ready to paste into a shell."""
    return "python3 " + shlex.join(arguments)


def launcher(name, python, script):
    """The file name and the bytes of a command that runs a script with this interpreter."""
    return name, f"#!/bin/sh\nexec {shlex.quote(python)} -B {shlex.quote(script)} \"$@\"\n".encode()


if __name__ == "__main__" and sys.argv[1:2] == ["--supervise"]:
    raise SystemExit(_supervise(sys.argv[2:]))
