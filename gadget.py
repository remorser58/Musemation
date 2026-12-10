"""One opt-in turn through a locally paired Linux musegadget executable."""

import os
import selectors
import signal
import subprocess
import sys
import time
import uuid
from contextlib import suppress


_INTRO = b"Return a text answer only. Do not use external services or take actions.\n"
_PROMPT_LIMIT = 48 * 1024
_ANSWER_LIMIT = 64 * 1024
GRACE_SECONDS = 5


def _read_answer(proc: subprocess.Popen, deadline: float) -> bytes:
    """Enforce a byte cap while reading, even if stdout never closes."""
    data = bytearray()
    with proc.stdout as pipe, selectors.DefaultSelector() as events:
        events.register(pipe, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not events.select(remaining):
                raise TimeoutError
            chunk = os.read(pipe.fileno(), min(8192, _ANSWER_LIMIT + 1 - len(data)))
            if not chunk:
                return bytes(data)
            data.extend(chunk)
            if len(data) > _ANSWER_LIMIT:
                raise ValueError("answer too large")


def _stop(proc: subprocess.Popen) -> None:
    # The child started its own session. Also stop helpers holding the pipe open.
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        with suppress(OSError):
            proc.kill()
    with suppress(OSError, subprocess.TimeoutExpired):
        proc.wait(timeout=1)


def ask(binary: str, session_id: str, prompt: str, wait: int) -> tuple[str, str | None]:
    """Run once. The caller supplies a fresh UUID4 and owns durable deduplication.

    Only a definite pre-launch error is a failure. Any ambiguous delivery
    after launch must stay uncertain, including a timeout with partial output.
    The official CLI takes text in argv, which may be visible to local users.
    """
    if (not sys.platform.startswith("linux")
            or not isinstance(binary, str) or not os.path.isabs(binary)
            or not isinstance(session_id, str) or len(session_id) != 36
            or type(wait) is not int or not 1 <= wait <= 600
            or not isinstance(prompt, str) or len(prompt) > _PROMPT_LIMIT
            or not prompt.strip() or "\x00" in prompt):
        return "failed", None

    try:
        import pwd

        sid = uuid.UUID(session_id)
        text = prompt.encode("utf-8")
        if (sid.version != 4 or str(sid) != session_id or len(text) > _PROMPT_LIMIT
                or not os.path.isfile(binary) or not os.access(binary, os.X_OK)):
            return "failed", None
        home = pwd.getpwuid(os.geteuid()).pw_dir
        if not os.path.isabs(home):
            return "failed", None
        deadline = time.monotonic() + wait + GRACE_SECONDS
        proc = subprocess.Popen(
            [binary, "send-user-msg", "--session-id", session_id,
             "--wait", str(wait), _INTRO + text],
            shell=False, start_new_session=True, close_fds=True, cwd="/",
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env={"HOME": home, "PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8"},
        )
    except (ImportError, KeyError, OSError, ValueError, subprocess.SubprocessError):
        return "failed", None

    try:
        data = _read_answer(proc, deadline)
        if proc.wait(timeout=max(0, deadline - time.monotonic())) == 0:
            answer = data.decode("utf-8")
            if answer.strip():
                return "completed", answer
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    finally:
        if proc.returncode is None:
            _stop(proc)
    return "uncertain", None
