"""Private, persistent Chromium transport. Prompts travel over stdin, never argv.

The bridge never logs into an account, extracts cookies or retries a submission.
An account may instead send through a browser profile its owner already signed in to,
of Aside Browser or, on macOS, of Google Chrome: the driver then opens one tab there
(through the Aside CLI, or through Apple Events) and owns no profile.
Browser UI contracts are in browser_driver.mjs; the durable job ledger remains
the caller's authority. Both projects ship exactly the same bridge and driver.
"""
import fcntl
import json
import os
from pathlib import Path
import queue
import re
import select
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit

from ledger import DEFAULT_ACCOUNT, valid_account

MAX_FRAME = 1024 * 1024
MAX_ENVELOPE = 48 * 1024
PROVIDERS = {"duet": "duetomation", "duetomation": "duetomation",
             "muse": "musemation", "musemation": "musemation"}
ASIDE_PROFILE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
CHROME_PROFILE = re.compile(r"Default|Profile [1-9][0-9]{0,3}")


class BrowserError(Exception):
    """An operational error with no credentials or page text in its message."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def private_directory(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077 or path.resolve() != path):
        raise BrowserError("browser_directory_refused")


def aside_command():
    """The Aside CLI of this computer, or None: `aside` on PATH, else ~/.local/bin/aside."""
    for candidate in (shutil.which("aside"), str(Path.home() / ".local" / "bin" / "aside")):
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return str(Path(candidate).absolute())
    return None


def chrome_root():
    """Where Google Chrome keeps its profiles on macOS."""
    return Path.home() / "Library" / "Application Support" / "Google" / "Chrome"


def chrome_tools():
    """The system tools that reach Google Chrome on a Mac, or None elsewhere."""
    if sys.platform != "darwin":
        return None
    tools = {name: shutil.which(tool) for name, tool in (("command", "osascript"), ("opener", "open"))}
    return {name: str(Path(found).absolute()) for name, found in tools.items()} if all(tools.values()) else None


def provider_url(provider, url):
    expected = "claude.ai" if provider == "duetomation" else "muse.ai"
    url = url or ("https://claude.ai/duet" if provider == "duetomation"
                  else "https://muse.ai/thread/new")
    try:
        parsed = urlsplit(url)
        valid = (parsed.scheme == "https" and parsed.hostname == expected
                 and parsed.port in (None, 443) and not parsed.username
                 and not parsed.password and not parsed.query and not parsed.fragment)
        path = parsed.path.rstrip("/")
        valid = valid and (bool(re.fullmatch(r"/duet(?:/chan_[A-Za-z0-9]{8,64})?", path))
                          if provider == "duetomation" else path in ("", "/thread/new"))
    except (ValueError, TypeError):
        valid = False
    if not valid:
        raise BrowserError("browser_url_refused")
    return "https://" + expected + (path or "/")


class BrowserBridge:
    """One provider, one dedicated browser, one active turn.

    With `aside`, an Aside Browser profile ID, or `chrome`, the directory name of a Google
    Chrome profile on this Mac, the bridge sends through that already signed-in profile
    instead. It then has no Chromium and no profile directory of its own.

    status() starts the owned browser if needed but never sends a model request.
    Leave a non-headless status session open for the owner to sign in. Duet needs
    an explicitly configured private channel URL to send. ask() returns a ledger
    outcome and either a completed plain-text response or None. Anything lost
    after the request reaches the driver is conservatively uncertain.
    """

    def __init__(self, provider, home, chromium, url=None, headless=False, account=DEFAULT_ACCOUNT,
                 aside=None, chrome=None):
        if provider not in PROVIDERS:
            raise BrowserError("unknown_browser_provider")
        if not valid_account(account):
            raise BrowserError("invalid_account")
        self.provider = PROVIDERS[provider]
        self.home = Path(home).expanduser().absolute()
        self.url = provider_url(self.provider, url)
        self.aside, self.chrome = aside, chrome
        # The signed-in place this bridge sends through, as (kind, profile), or None for its own window.
        self.attached = ("aside", aside) if aside is not None else ("chrome", chrome) if chrome is not None else None
        if self.attached is None:
            self.chromium = str(Path(chromium or "").expanduser().absolute())
            if not chromium or not Path(self.chromium).is_file() or not os.access(self.chromium, os.X_OK):
                raise BrowserError("chromium_missing")
        elif aside is not None and chrome is not None:
            raise BrowserError("browser_session_refused")
        elif aside is not None:
            if not isinstance(aside, str) or not ASIDE_PROFILE.fullmatch(aside):
                raise BrowserError("aside_profile_refused")
            self.chromium = None
            self.command = aside_command()
            if not self.command:
                raise BrowserError("aside_missing")
        else:
            if not isinstance(chrome, str) or not CHROME_PROFILE.fullmatch(chrome):
                raise BrowserError("chrome_profile_refused")
            self.chromium = None
            self.tools = chrome_tools()
            if not self.tools:
                raise BrowserError("chrome_session_unsupported")
            # Chrome would make a profile of a name it does not know. Only one that exists is used.
            if not (chrome_root() / chrome / "Preferences").is_file():
                raise BrowserError("chrome_profile_missing")
        self.headless = bool(headless)
        area = self.home / "browser"
        if account != DEFAULT_ACCOUNT:
            area = area / ("account-" + account)
        self.profile_path = area / self.provider
        self._state = threading.RLock()
        self._launch = threading.Lock()
        self._write = threading.Lock()
        self._turn = threading.Lock()
        self._pending = {}
        self._sequence = 0
        self._process = self._lockfile = None
        self._closed = False

    def _prepare(self):
        if self._lockfile is not None:
            return
        private_directory(self.home)
        private_directory(self.home / "browser")
        area = self.profile_path.parent
        if area != self.home / "browser":
            private_directory(area)
        if self.attached is None:
            self.profile = self.profile_path
            private_directory(self.profile)
        self.receipts = area / (self.provider + "-receipts")
        private_directory(self.receipts)
        lock_path = area / (self.provider + ".lock")
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        lock = os.fdopen(fd, "a+")
        info = os.fstat(lock.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_nlink != 1):
            lock.close()
            raise BrowserError("browser_profile_refused")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock.close()
            raise BrowserError("browser_profile_busy") from None
        if self.attached is not None:
            self._lockfile = lock
            return
        marker = self.profile / "bridge-profile.json"
        expected = {"format": 1, "provider": self.provider, "purpose": "dedicated-2api-browser"}
        try:
            if not marker.exists():
                # Never adopt an existing personal browser profile. The lock is
                # already held so two first launches cannot race its creation.
                if any(self.profile.iterdir()):
                    raise BrowserError("browser_profile_refused")
                fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, "w") as out:
                    json.dump(expected, out)
                    out.flush()
                    os.fsync(out.fileno())
            fd = os.open(marker, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "r") as stream:
                info = os.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                        or info.st_mode & 0o077 or info.st_nlink != 1 or info.st_size > 256
                        or json.load(stream) != expected):
                    raise BrowserError("browser_profile_refused")
        except (OSError, ValueError, BrowserError):
            lock.close()
            raise BrowserError("browser_profile_refused") from None
        self._lockfile = lock

    def _read(self, process):
        try:
            while True:
                line = process.stdout.readline(MAX_FRAME + 1)
                if not line:
                    break
                if len(line) > MAX_FRAME or not line.endswith(b"\n"):
                    break
                try:
                    message = json.loads(line)
                    if not isinstance(message, dict) or type(message.get("id")) is not int:
                        break
                except (ValueError, UnicodeError):
                    break
                with self._state:
                    target = self._pending.pop((process.pid, message["id"]), None)
                if target:
                    target.put(message)
        finally:
            with self._state:
                waiting = [(key, value) for key, value in self._pending.items() if key[0] == process.pid]
                for key, value in waiting:
                    self._pending.pop(key, None)
                    value.put({"error": "browser_driver_disconnected"})
            # Invalid framing is terminal, just like an EOF. The supervisor
            # remains the group leader until all browser descendants are gone.
            self.close(_expected=process)

    def _start(self):
        with self._launch:
            return self._start_locked()

    def _start_locked(self):
        with self._state:
            if self._closed:
                raise BrowserError("browser_closed")
            if self._process and self._process.poll() is None:
                return
            if self._process is not None:
                # Reconnect is explicit: close this bridge and construct another.
                raise BrowserError("browser_driver_disconnected")
            node = shutil.which("node")
            if not node:
                raise BrowserError("node_missing")
            try:
                self._prepare()
            except OSError:
                raise BrowserError("browser_directory_unavailable") from None
            allowed = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "DISPLAY", "WAYLAND_DISPLAY",
                       "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "XAUTHORITY",
                       "ASIDE_CLI_INSTALL_DIR", "ASIDE_CLI_AUTH_PATH", "ASIDE_PRODUCT_VARIANT")
            env = {name: os.environ[name] for name in allowed if name in os.environ}
            try:
                self._process = subprocess.Popen(
                    [sys.executable, str(Path(__file__).absolute()), "--browser-supervise",
                     node, str(Path(__file__).with_name("browser_driver.mjs"))],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    cwd=self.home, env=env, start_new_session=True,
                    pass_fds=(self._lockfile.fileno(),))
                os.set_blocking(self._process.stdin.fileno(), False)
            except OSError:
                self._lockfile.close()
                self._lockfile = None
                raise BrowserError("browser_driver_unavailable") from None
            threading.Thread(target=self._read, args=(self._process,), daemon=True).start()
        request = {"provider": self.provider, "receipts": str(self.receipts), "url": self.url}
        if self.attached is None:
            request.update(chromium=self.chromium, profile=str(self.profile), headless=self.headless)
        elif self.aside is not None:
            request["aside"] = {"profile": self.aside, "command": self.command}
        else:
            request["chrome"] = {"profile": self.chrome, **self.tools}
        try:
            self._rpc("start", request, 40)
        except BrowserError:
            self.close()
            raise

    def _rpc(self, op, args, timeout, cancel_event=None):
        with self._state:
            process = self._process
            if self._closed or process is None or process.poll() is not None:
                raise BrowserError("browser_driver_disconnected")
            self._sequence += 1
            rid = self._sequence
            response = queue.Queue(maxsize=1)
            self._pending[(process.pid, rid)] = response
        packet = json.dumps({"id": rid, "op": op, **args}, ensure_ascii=True, allow_nan=False).encode() + b"\n"
        if len(packet) > MAX_FRAME:
            with self._state:
                self._pending.pop((process.pid, rid), None)
            raise BrowserError("browser_request_too_large")
        try:
            end = time.monotonic() + timeout
            def interrupted():
                return ((cancel_event is not None and cancel_event.is_set())
                        or time.monotonic() >= end or self._closed)
            while not self._write.acquire(timeout=.1):
                if interrupted():
                    self.close()
                    raise BrowserError("browser_request_interrupted")
            try:
                sent = 0
                while sent < len(packet):
                    if interrupted():
                        self.close()
                        raise BrowserError("browser_request_interrupted")
                    writable = select.select([], [process.stdin.fileno()], [], .1)[1]
                    if writable:
                        try:
                            sent += os.write(process.stdin.fileno(), packet[sent:])
                        except BlockingIOError:
                            pass
            finally:
                self._write.release()
            while True:
                if interrupted():
                    # Killing the process group stops our page interaction. It cannot
                    # undo a remote click; the caller must keep the job uncertain.
                    self.close()
                    raise BrowserError("browser_request_interrupted")
                try:
                    result = response.get(timeout=min(.1, max(.001, end - time.monotonic())))
                    break
                except queue.Empty:
                    pass
        except (OSError, ValueError):
            raise BrowserError("browser_driver_disconnected") from None
        finally:
            with self._state:
                self._pending.pop((process.pid, rid), None)
        if "error" in result:
            code = result["error"]
            raise BrowserError(code if isinstance(code, str) and re.fullmatch(r"[a-z_]{1,80}", code)
                               else "browser_driver_invalid_response")
        data = result.get("result")
        if not isinstance(data, dict):
            raise BrowserError("browser_driver_invalid_response")
        return data

    def status(self):
        return self._look("status")

    def _look(self, op):
        try:
            self._start()
            return self._rpc(op, {}, 25)
        except BrowserError as exc:
            return {"ready": False, "code": exc.code, "provider": self.provider, "transport": "browser",
                    "restart_required": self._closed or self._process is not None}

    start = status

    def sight(self):
        """Put the session's window where its browser shows it, and return the status that follows.

        A browser stops a page it shows nowhere, and status() then says browser_window_hidden. The
        window moves only where that takes nothing from its owner: never over the application they
        work in. It goes back after the next turn, or at the next status() when no turn came.
        Never sends anything.
        """
        return self._look("sight")

    def show(self, reason=""):
        """Show the tab of an attached profile to its owner, with `reason` as the note. Never sends anything.

        True when the tab was shown. A session that is gone reports that through status().
        """
        try:
            self._rpc("show", {"reason": reason if isinstance(reason, str) else ""}, 15)
        except BrowserError:
            return False
        return True

    def ask(self, job_id, prompt, timeout, cancel_event=None):
        if (not isinstance(job_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,96}", job_id)
                or not isinstance(prompt, str) or not prompt.strip() or "\0" in prompt
                or type(timeout) not in (int, float) or not 1 <= timeout <= 86400):
            return "failed", None
        try:
            if len(prompt.encode("utf-8")) > MAX_ENVELOPE:
                return "failed", None
        except UnicodeError:
            return "failed", None
        if cancel_event is not None and cancel_event.is_set():
            return "failed", None
        if not self._turn.acquire(blocking=False):
            return "failed", None
        try:
            try:
                self._start()
            except BrowserError:
                return "failed", None
            try:
                result = self._rpc("ask", {"job_id": job_id, "prompt": prompt, "timeout": timeout},
                                   timeout + 3, cancel_event)
            except BrowserError:
                return "uncertain", None
            outcome, output = result.get("outcome"), result.get("output")
            if outcome == "completed":
                try:
                    valid = (isinstance(output, str) and bool(output.strip()) and "\0" not in output
                             and len(output.encode("utf-8")) <= 65536)
                except UnicodeError:
                    valid = False
                if not valid:
                    return "uncertain", None
                return outcome, output
            return (outcome, None) if outcome in ("failed", "uncertain", "login_required", "quota_exhausted") else ("uncertain", None)
        finally:
            self._turn.release()

    def close(self, _expected=None):
        with self._state:
            if self._closed or (_expected is not None and self._process is not _expected):
                return
            self._closed = True
            process, lock = self._process, self._lockfile
            self._lockfile = None
        if process is not None:
            if process.poll() is None and self.attached is not None and process.stdin:
                # The owner's browser keeps a tab nobody closed. At the end of its input the
                # driver closes its tab and leaves, before the group is stopped.
                held = self._write.acquire(timeout=1)
                try:
                    process.stdin.close()
                except OSError:
                    pass
                finally:
                    if held:
                        self._write.release()
                try:
                    process.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    pass
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                    process.wait(timeout=3)
                except (OSError, subprocess.TimeoutExpired):
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.wait(timeout=2)
                    except (OSError, subprocess.TimeoutExpired):
                        pass
            for stream in (process.stdin, process.stdout):
                if stream:
                    try:
                        stream.close()
                    except OSError:
                        pass
        if lock is not None:
            lock.close()

    def restart(self):
        """Explicit owner recovery for subsequent work, preserving all receipts.

        Calling this never resubmits a job. The runner must keep its durable
        dispatch hold until the owner explicitly resumes that route.
        """
        if not self._turn.acquire(blocking=False):
            return {"ready": False, "code": "browser_busy", "provider": self.provider, "transport": "browser"}
        try:
            with self._launch:
                self.close()
                with self._state:
                    self._process = None
                    self._pending.clear()
                    self._closed = False
                try:
                    self._start_locked()
                    return self._rpc("status", {}, 25)
                except BrowserError as exc:
                    return {"ready": False, "code": exc.code, "provider": self.provider, "transport": "browser",
                            "restart_required": True}
        finally:
            self._turn.release()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def _supervise(node, driver):
    """Keep the process-group ID and inherited profile lock alive during cleanup.

    The Node child and Chromium share this owned session. Even if Node crashes,
    the group leader survives long enough to terminate every descendant before
    releasing its inherited flock. No signal is sent to a reaped/reused PID.
    """
    if os.getsid(0) != os.getpid() or os.getpgrp() != os.getpid():
        return 2
    stopping = threading.Event()
    for name in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(name, lambda *_: stopping.set())
    try:
        process = subprocess.Popen([node, driver], stdin=None, stdout=None, stderr=subprocess.DEVNULL)
        while process.poll() is None and not stopping.wait(.05):
            pass
    finally:
        # Ignore our own TERM while gracefully stopping Node/Chromium. A final
        # group KILL includes this still-live leader, so its ID cannot be reused
        # between identifying the group and signalling it.
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        os.killpg(os.getpid(), signal.SIGTERM)
        time.sleep(.2)
        os.killpg(os.getpid(), signal.SIGKILL)
    return 0


if __name__ == "__main__" and len(sys.argv) == 4 and sys.argv[1] == "--browser-supervise":
    raise SystemExit(_supervise(sys.argv[2], sys.argv[3]))
