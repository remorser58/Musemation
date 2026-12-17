"""Local API and distinct connector listener. Run in the foreground."""
import argparse
from contextlib import ExitStack, contextmanager
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
from socketserver import TCPServer
import stat
import sys
import threading
import time

import chat
import api_product
import responses_api
import gadget
from ledger import (ACCOUNT_NAME, ACTIVE_JOBS, DEFAULT_ACCOUNT, FAILURE_SECONDS, FINAL, MAX_ACCOUNTS, MAX_RUNS,
                    MODELS, RUN_PAGE, OUTPUT_BYTES, PROMPT_BYTES, REPLAY_SECONDS, TTL_SECONDS, VERSION,
                    Ledger, Problem, require, valid_account)
import omp_profile
import worker
import workspace
from workspace import Workspace

LIMIT = 512 * 1024
KEYS = ("owner",) + MODELS
DEFAULT_HOME = Path.home() / ".musemation"
ERROR_TYPES = {401:"authentication_error", 403:"permission_error", 429:"rate_limit_error"}
# What to do next, by error code. Programs branch on the code; this text is for people.
HINTS = {
    "unauthorized": "Use owner.key on the owner port and the worker key on the connector port.",
    "invalid_browser_binding": "Use the dedicated browser profile created by the 2api entry point.",
    "browser_account_unsupported": "Use a browser account listed by GET /v1/accounts or register it with setup --account.",
    "invalid_account": "Use a worker account from GET /v1/accounts with 1 to 32 lowercase ID characters.",
    "invalid_accounts": "Use distinct worker accounts including default and a positive local account cap.",
    "unknown_account": "Check the active accounts with GET /v1/accounts on the owner port.",
    "accounts_paused": "Each worker account is held. Inspect GET /v1/accounts before resuming one.",
    "account_dispatch_cap": "This account reached its local five-hour dispatch cap. Wait for the window.",
    "invalid_idempotency_key": "Send Idempotency-Key with 1 to 96 characters from a-z, A-Z, 0-9 and ._:-.",
    "idempotency_conflict": "This key already holds a different request. Use a new key for a new request.",
    "invalid_model_or_role": f"Use model {MODELS[0]} and role worker, reviewer or researcher.",
    "invalid_prompt": f"Send a non-empty prompt of at most {PROMPT_BYTES} UTF-8 bytes.",
    "context_length_exceeded": f"The transcript exceeds {PROMPT_BYTES} UTF-8 bytes. Shorten or summarize it.",
    "still_running": "The job is not finished. Send the same request again to keep waiting for it.",
    "tools_unsupported": "Text only. Remove tools and tool_choice.",
    "text_messages_only": "Send text messages with the role system, developer, user or assistant.",
    "invalid_stream_options": "Send stream_options only with stream=true, as an object with include_usage.",
    "response_format_unsupported": "Text only. Remove response_format or set its type to text.",
    "unsupported_chat_fields": "Send model, messages, stream and the controls that GET /v1/capabilities lists.",
    "queue_full": "Wait for unfinished jobs to end.",
    "job_not_found": "Use the id returned when the job was created.",
    "manual": "Dispatch is paused. Resume it when you are ready.",
    "uncertain": "A delivery could not be confirmed. Check the app for the earlier job, then resume dispatch.",
    "quota_exhausted": "The provider reported its limit. Check the account, then resume dispatch.",
    "login_required": "Sign in to the app again, then resume dispatch.",
    "local_dispatch_cap": "The local five-hour dispatch cap is reached. Wait, or restart with a higher cap.",
    "failed": "The worker reported a failure. Nothing is sent again on its own. Use a new key to try "
              "again; a request without a key may try again after a minute.",
    "cancelled": "The job was cancelled. Nothing is sent again on its own. Use a new key to try again; "
                 "a request without a key may try again after a minute.",
    "expired": "The job passed its deadline before delivery. Use a new key to send it again; a request "
               "without a key may try again after a minute.",
    "workspace_disabled": "Start the server with --workspace to allow file access.",
    "write_denied": "Changing files needs --allow-write on the server, role worker and workspace write or exec.",
    "exec_denied": "Running commands needs --allow-exec on the server, role worker and workspace exec.",
    "exec_busy": "Another command is still running on this server. Wait for its result.",
    "exec_limit": f"This job ran {MAX_RUNS} commands, the most that one job may run.",
    "server_stopping": "The server is stopping. Nothing was run.",
    "invalid_after": "The only query on this path is after, a whole number: next_after of the page before.",
    "stale_or_wrong_ticket": "Call reserve again. A ticket belongs to one job.",
    "muse_transport_changed": "The server now uses another transport than this request pinned. Submit again.",
    # Requests: a field, a header or the transport.
    "invalid_request": "A field is missing, unknown or of the wrong type. Compare the request with the README "
                       "example for this path.",
    "invalid_messages": "Send messages as a list of 1 to 128 items.",
    "invalid_message_content": "Each message needs non-empty text content without NUL characters.",
    "last_user_message_required": "The last message must have the role user.",
    "invalid_ttl": f"ttl_seconds must be a whole number from {TTL_SECONDS[0]} to {TTL_SECONDS[1]}.",
    "invalid_workspace": "workspace must be none, read, write or exec.",
    "unknown_model": f"Use model {MODELS[0]}.",
    "invalid_wait": "The only query on this path is wait, a whole number from 0 to 25 seconds.",
    "not_found": "No such path on this listener. The owner API and the connector use different ports.",
    "post_only": "Use POST on this path.",
    "json_only": "Send Content-Type: application/json.",
    "length_required": "Send a Content-Length header.",
    "oversize": "Send a non-empty body of at most 512 KiB.",
    "truncated_request": "The body was shorter than its Content-Length. Nothing was accepted. Send it again.",
    "malformed_json": "The body must be one JSON object without duplicate keys or non-finite numbers.",
    "unsupported_encoding": "Send the body with Content-Length, not chunked.",
    "duplicate_header": "A header this request depends on was sent more than once. Send it once.",
    "browser_origin_forbidden": "Requests from a browser page are refused. Call the server from a local "
                                "program or the registered connector, without an Origin header.",
    "invalid_host": "Address the server as 127.0.0.1 with its port. The connector may also use the exact "
                    "DNS name given with --public-host.",
    "unsupported_protocol": "Use an MCP protocol version that the server's initialize reply accepts.",
    # The connector: reserve, receive, report and the file tools.
    "inactive_transport": "The owner runs this server on its other transport. Stop: there is no work on "
                          "this path.",
    "unknown_action": "Unknown tool. Read the tool list again.",
    "invalid_arguments": "A tool argument is missing, unknown or not a string where one is required. Read "
                         "the tool's schema.",
    "invalid_ticket": "Send id and ticket as the strings that reserve returned.",
    "already_dispatched": "This job was already received, and a job is handed over once. If you hold its "
                          "task, report the result. Otherwise stop.",
    "dispatch_paused": "Dispatch is paused. The owner checks the earlier job and resumes before work continues.",
    "invalid_outcome": "outcome must be completed, failed, uncertain, quota_exhausted or login_required.",
    "invalid_output": f"A completed report needs non-empty output of at most {OUTPUT_BYTES} UTF-8 bytes.",
    "output_not_allowed": "Send output only with the outcome completed.",
    "stale_or_conflicting_result": "This job already has a different report. The first report stands.",
    "not_received": "This job is reserved but not received. Call receive with the same id and ticket, then "
                    "report.",
    "not_running": "Workspace tools and skill_read work only while the job is running: after receive and "
                   "before report.",
    "workspace_denied": "This job was not granted workspace access.",
    "workspace_paused": "Dispatch is paused, so the workspace tools are closed. The owner resumes first.",
    "workspace_unavailable": "The project folder is missing or is no longer a folder. The owner restores it "
                             "or restarts the server with --workspace.",
    "workspace_changed": "The project folder or the command write policy changed. Restore the original "
                         "settings to finish this job, or submit a new authorized job.",
    "workspace_rejected": "The request was refused. Check the path and arguments against WORKSPACE.md.",
    "skill_not_found": "No such skill or file. Use a name from the profile's skill list and a path the "
                       "skill links to, relative to its folder.",
    "skill_rejected": "The skill file was refused. Check the path against the skill's own links.",
}
# Reasons of a refused file request. Each says what to do; the word stays for programs.
REASONS = {**workspace.REASONS, **omp_profile.REASONS}


def error_body(status, code, detail=None, **extra):
    kind = ERROR_TYPES.get(status, "api_error" if status >= 500 else "invalid_request_error")
    if code in ("workspace_rejected", "skill_rejected") and detail in REASONS:
        # The reason stays a word for programs. The message says what to do about it.
        detail, extra = REASONS[detail], {"reason":detail, **extra}
    return {"error":{"code":code, "type":kind,
                     "message":detail or HINTS.get(code) or code.replace("_", " "), **extra}}


HINTS.update(responses_api.HINTS)


def failure(job):
    """Status and body for a chat job that has no answer."""
    state = job["state"]
    if state not in FINAL:
        return 504, error_body(504, "still_running", job_id=job["id"])
    code = 429 if state == "quota_exhausted" else 409 if state == "cancelled" else 502
    return code, error_body(code, state, job_id=job["id"])


def private(home):
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = home.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise SystemExit("Use an owner-only directory with permissions 0700.")


def create_key(path):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as stream:
        stream.write(secrets.token_urlsafe(32) + "\n")


def worker_account(label):
    return DEFAULT_ACCOUNT if label == MODELS[0] else label.removeprefix("account.")


def keys(home, create=False):
    named = sorted(p.stem for p in home.glob("account.*.key"))
    if len(named) >= MAX_ACCOUNTS or any(not valid_account(worker_account(n))
                                         or worker_account(n) == DEFAULT_ACCOUNT for n in named):
        raise SystemExit("Invalid worker account key filenames or too many accounts.")
    result = {}
    if named and any(not os.path.lexists(home / (name + ".key")) for name in KEYS):
        raise SystemExit("A pool key is present but a bootstrap key is missing. Restore the original key.")
    for name in (*KEYS, *named):
        path = home / (name + ".key")
        if create and name in KEYS and not os.path.lexists(path):
            create_key(path)
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, encoding="ascii") as stream:
                st = os.fstat(fd)
                if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077
                        or st.st_nlink != 1 or st.st_size > 256):
                    raise SystemExit("Each key must be a private regular file with permissions 0600.")
                key = stream.read(257).strip()
        except FileNotFoundError:
            raise SystemExit("Missing key. Run server.py init for first use, or restore the key.") from None
        except (OSError, UnicodeError):
            raise SystemExit("Cannot read the private key file.") from None
        if not re.fullmatch(r"[a-zA-Z0-9_-]{40,128}", key) or key in result.values():
            raise SystemExit("Invalid or repeated key.")
        result[name] = key
    return result


def account_key(home, account, remove=False):
    if not valid_account(account) or account == DEFAULT_ACCOUNT:
        raise SystemExit("Use a named account: 1 to 32 lowercase ID characters. default uses the bootstrap key.")
    with instance(home):
        auth = keys(home)
        label = "account." + account
        path = home / (label + ".key")
        if not remove and label in auth:
            return path  # Never rotate a credential on a repeated provisioning command.
        if remove and label not in auth:
            raise SystemExit("Unknown worker account.")
        if not remove and len(auth) - 1 >= MAX_ACCOUNTS:
            raise SystemExit(f"At most {MAX_ACCOUNTS} worker accounts, including default.")
        if Ledger(home / "jobs.sqlite3").account_busy(account):
            raise SystemExit("Finish or cancel jobs bound to this account, or restore its original key.")
        if remove:
            path.unlink()
        else:
            create_key(path)
        return path


@contextmanager
def instance(home):
    import fcntl
    with (home / "server.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("A server already owns this directory.") from None
        yield


def unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate key")
    return obj


def invalid_number(_):
    raise ValueError("invalid number")


class ConnectionStatus:
    """Observations for this run only. No credentials, job content or identity claims."""

    def __init__(self, clock):
        self._lock = threading.Lock()
        self._clock = clock
        self._workers = {}
        self._reply = None

    def observe(self, action, result, account=DEFAULT_ACCOUNT):
        with self._lock:
            self._workers[account] = int(self._clock())
            if (action == "report" and result.get("state") == "completed"
                    and result.get("replay") is False):
                self._reply = self._workers[account]

    def snapshot(self, transport, *, eligible=None):
        with self._lock:
            last = max((at for account, at in self._workers.items()
                        if eligible is None or account in eligible), default=None)
            return {"transport":transport, "worker_seen_at":last,
                    "reply_seen_at":self._reply}


def connection_status(store):
    # The two listeners and the optional device loop share one in-memory ledger object.
    return vars(store).setdefault("_connection_status", ConnectionStatus(store.clock))


class Endpoint(ThreadingHTTPServer):
    request_queue_size = 32
    daemon_threads = True
    keepalive = 15  # seconds between comment lines on a held stream
    held = 8        # streams kept open at once, well below the request slots

    def __init__(self, port, store, auth, owner, public_host=None, chat_wait=30, keyless=False,
                 product=False):
        self.store, self.auth, self.owner = store, auth, owner
        self.product = product
        self.activity = connection_status(store)
        self.public_host, self.chat_wait, self.keyless = public_host, chat_wait, keyless
        self.slots = threading.BoundedSemaphore(32 if owner else 12)
        self.holds = threading.BoundedSemaphore(self.held)
        super().__init__(("127.0.0.1", port), Handler)

    def server_bind(self):
        # Both listeners use numeric loopback. Binding must not wait for a
        # reverse DNS lookup; Host authentication is checked separately.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def drain(self, seconds):
        """Let held streams send their last event before the process exits."""
        until, taken = time.monotonic() + seconds, 0
        while taken < self.held and self.holds.acquire(timeout=max(0, until - time.monotonic())):
            taken += 1
        for _ in range(taken):
            self.holds.release()

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


class Handler(BaseHTTPRequestHandler):
    server_version = "Musemation/" + VERSION
    sys_version = ""
    timeout = 10
    committed = False  # True once a held stream has sent its 200 and headers
    finished = False   # True once a whole response, or the last event of a held stream, was written

    def log_message(self, *args):
        pass

    def header(self, name, default=""):
        values = self.headers.get_all(name) or []
        require(len(values) <= 1, "duplicate_header")
        return values[0] if values else default

    def authenticate(self):
        require(self.header("Origin", None) is None, "browser_origin_forbidden", 403)
        allowed = {"127.0.0.1:%d" % self.server.server_port, "localhost:%d" % self.server.server_port}
        if not self.server.owner and self.server.public_host:
            allowed.update((self.server.public_host, self.server.public_host + ":443"))
        require(self.header("Host").lower() in allowed, "invalid_host", 403)
        auth = self.header("Authorization")
        require(auth.isascii() and auth.startswith("Bearer "), "unauthorized", 401)
        name = next((n for n, k in self.server.auth.items() if hmac.compare_digest(auth[7:], k)), None)
        require(name is not None and (name == "owner") == self.server.owner, "unauthorized", 401)
        return name

    def read_object(self):
        require("Transfer-Encoding" not in self.headers, "unsupported_encoding")
        if (self.server.owner and self.server.product and
                re.fullmatch(r"/v1/responses/resp_[0-9a-f-]{36}/cancel", self.path)
                and self.header("Content-Length", None) in (None, "0")):
            return {}
        require(self.header("Content-Type").split(";")[0].strip().lower() == "application/json",
                "json_only", 415)
        size = self.header("Content-Length")
        require(re.fullmatch("[0-9]{1,9}", size), "length_required", 411)
        require(0 < int(size) <= LIMIT, "oversize", 413)
        raw = self.rfile.read(int(size))
        require(len(raw) == int(size), "truncated_request")
        try:
            obj = json.loads(raw.decode("utf-8"), object_pairs_hook=unique,
                             parse_constant=invalid_number)
            # Reject lone surrogates before any durable state change.
            json.dumps(obj, ensure_ascii=False, allow_nan=False).encode()
        except (ValueError, UnicodeError, RecursionError):
            raise Problem(400, "malformed_json") from None
        require(isinstance(obj, dict))
        return obj

    def send(self, status, value=None, extra=None):
        sse = isinstance(value, bytes)
        body = (value if sse else (b"" if value is None else
                json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()))
        self.send_response(status)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8" if sse else "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        headers = {}
        if status >= 400 or status == 202:
            headers["X-Should-Retry"] = "false"
        if status == 401:
            headers["WWW-Authenticate"] = "Bearer"
        if status == 405:
            headers["Allow"] = "POST"
        headers.update(extra or {})
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)
        self.finished = True

    def gone(self):
        """True when the client has closed its side, so it is not reading this reply.

        Asked before the reply is written. The kernel accepts one more write to a closed
        peer, so a write that succeeds says nothing about a client that already gave up."""
        sock = self.connection
        wait = sock.gettimeout()
        try:
            sock.settimeout(0)
            return sock.recv(1, socket.MSG_PEEK) == b""
        except (BlockingIOError, InterruptedError):
            return False  # open, with nothing more sent
        except OSError:
            return True
        finally:
            sock.settimeout(wait)

    def hold(self, key, job, extra, completion=None, stream_error=None):
        """Keep one stream open until its job ends. False when no hold is free.
        `key` is the key the server made for a keyless request, or None for the client's own."""
        db = self.server.store
        completion = completion or chat.completion
        stream_error = stream_error or chat.stream_error
        self.api_stream_error = stream_error
        if not self.server.holds.acquire(blocking=False):
            return False
        try:
            self.send_response(200)
            for name, value in {"Content-Type":"text/event-stream; charset=utf-8",
                                "Cache-Control":"no-store", "Connection":"close",
                                "X-Accel-Buffering":"no", **extra}.items():
                self.send_header(name, value)
            # From the first byte on, any failure is reported inside the stream.
            self.committed = True
            self.end_headers()
            while job["state"] not in FINAL and not db.stop.is_set():
                # A comment line keeps idle timers quiet. No blank line follows it:
                # some clients read one as an empty event.
                self.wfile.write(b": waiting\n")
                job = db.get(job["id"], self.server.keepalive)
            done = job["state"] == "completed"
            tell = key is not None and not done and job["state"] in FINAL and not self.gone()
            self.wfile.write(completion(job, True) if done else stream_error(failure(job)[1]))
            self.finished = True
            if tell:
                # Only a failure written to a client that had not closed starts the window.
                db.told(key)
        finally:
            self.server.holds.release()
        return True

    def fail(self, status, body):
        if self.finished:
            # Nothing may follow a finished response. The error being handled goes to the
            # server's own output. A failure whose return was not recorded is repeated,
            # never resent.
            raise
        if not self.committed:
            return self.send(status, body)
        try:
            self.wfile.write(getattr(self, "api_stream_error", chat.stream_error)(body))
        except OSError:
            pass

    def route_worker(self, label, data):
        db, model, account = self.server.store, MODELS[0], worker_account(label)
        require(db.routes[model] == "connector", "inactive_transport", 403)
        require(account in db.worker_accounts(model), "unauthorized", 401)
        require(self.command == "POST", "post_only", 405)

        def observe(action, result):
            self.server.activity.observe(action, result, account)

        if self.path == "/mcp":
            require(self.header("MCP-Protocol-Version", worker.VERSIONS[0]) in worker.VERSIONS,
                    "unsupported_protocol")
            result = worker.rpc(db, model, data, account=account, observe=observe, explain=error_body)
            return self.send(202 if result is None else 200, result)
        m = re.fullmatch(r"/work/(reserve|receive|report|skill_read|workspace_[a-z]{1,16})", self.path)
        require(m, "not_found", 404)
        result = worker.invoke(db, model, m.group(1), data, account=account)
        observe(m.group(1), result)
        return self.send(200, result)

    def route_owner(self, data):
        db, path = self.server.store, self.path
        if self.server.product:
            data = api_product.normalize(data)
            if self.command == "POST" and path == "/v1/responses":
                expected = self.header("X-Muse-Transport", None)
                require(expected is None or expected == db.routes["musemation"],
                        "muse_transport_changed", 409)
            if api_product.route(self, data, failure=failure, error_body=error_body):
                return
        if self.command == "GET":
            if path == "/v1/models":
                return self.send(200, {"object":"list", "data":[
                    {"id":m, "object":"model", "created":0, "owned_by":"local"} for m in MODELS]})
            if path == "/v1/capabilities":
                return self.send(200, {"object":MODELS[0] + ".capabilities", "version":VERSION,
                    "idempotency":{"header":"Idempotency-Key", "required":True,
                                   "unknown_outcome":"not_resent"},
                    "limits":{"prompt_bytes":PROMPT_BYTES, "output_bytes":OUTPUT_BYTES,
                              "ttl_seconds":list(TTL_SECONDS), "active_jobs":ACTIVE_JOBS,
                              "request_bytes":LIMIT},
                    "chat_controls_ignored":list(chat.IGNORED),
                    **({"api_product":api_product.capabilities(db)} if self.server.product else {}),
                    "keyless_chat":{"enabled":self.server.keyless, "replay_seconds":REPLAY_SECONDS,
                                    "failure_seconds":FAILURE_SECONDS,
                                    "same_request":"joins_or_replays",
                                    "stream":"held_sse_with_comments",
                                    "unfinished":"504_still_running"},
                    "transport":db.routes, "chat":"text_only",
                    "worker_accounts":list(db.worker_accounts(MODELS[0])),
                    "connection":self.server.activity.snapshot(db.routes[MODELS[0]]),
                    "stream":"buffered_sse", "tools":False, "usage":False,
                    "chat_wait_seconds":self.server.chat_wait, "fallback":False,
                    "workspace":worker.workspace_mode(db),
                    "omp_profile":db.profile.summary() if db.profile else None,
                    "exec":{"enabled":worker.workspace_mode(db) == "exec", "confinement":"sandbox-exec",
                            "project_writes":db.exec_writes_project(MODELS[0]),
                            "network":"+".join(kind for kind, on in (
                                ("internet", db.workspace and db.workspace.network),
                                ("local_sockets", db.workspace and db.workspace.sockets)) if on) or "none",
                            "timeout_seconds":list(workspace.EXEC_SECONDS), "runs_per_job":MAX_RUNS,
                            "runs_page":RUN_PAGE,
                            "output_bytes":workspace.OUTPUT_HEAD + workspace.OUTPUT_TAIL,
                            "record":"command_and_end_without_output"},
                    "quota_route":"provider_account_only",
                    "billing_verification":"unavailable"})
            if path == "/v1/accounts":
                return self.send(200, db.accounts_view())
            if path == "/v1/quota":
                return self.send(200, db.quota())
            m = re.fullmatch(r"/v1/jobs/([0-9a-f-]{36})/runs(?:\?(.*))?", path)
            if m:
                after = re.fullmatch("after=([0-9]{1,18})", m.group(2) or "after=0")
                require(after, "invalid_after")
                return self.send(200, db.runs(m.group(1), int(after.group(1))))
            m = re.fullmatch(r"/v1/jobs/([0-9a-f-]{36})(?:\?(.*))?", path)
            require(m, "not_found", 404)
            wait = re.fullmatch("wait=([0-9]{1,9})", m.group(2) or "wait=0")
            require(wait and int(wait.group(1)) <= 25, "invalid_wait")
            return self.send(200, db.get(m.group(1), int(wait.group(1))))
        if path in ("/v1/jobs", "/v1/chat/completions"):
            expected = self.header("X-Muse-Transport", None)
            require(expected is None or expected == db.routes["musemation"],
                    "muse_transport_changed", 409)
        if path == "/v1/jobs":
            job, fresh = db.submit(self.header("Idempotency-Key"), data)
            return self.send(201 if fresh else 200, job)
        if path == "/v1/chat/completions":
            normalized, stream = chat.parse(data)
            if self.server.product:
                account = self.header("X-Worker-Account", None)
                if account is not None:
                    normalized["account"] = account
            key = self.header("Idempotency-Key", None)
            keyless = key is None and self.server.keyless
            if keyless:
                # A stock OpenAI client sends no key. Identical requests share one job instead.
                normalized = chat.canonical(normalized)
                key = db.auto_key(normalized)
            job, _ = db.submit(key or "", normalized)
            headers = {"X-Job-Id":job["id"], "Location":"/v1/jobs/" + job["id"]}
            # A client that asked for a stream gets one, whether it sent a key or not.
            if stream and job["state"] not in FINAL and self.hold(key if keyless else None, job, headers):
                return
            job = db.get(job["id"], self.server.chat_wait)
            if job["state"] == "completed":
                return self.send(200, chat.completion(job, stream), headers)
            # Only legacy clients poll a 202 job. SDKs parse every 2xx as a completed chat.
            if not self.server.product and not keyless and not stream and job["state"] not in FINAL:
                return self.send(202, job, headers)
            code, body = failure(job)
            if code == 504:
                # The same request sent again joins this job, so a client may retry at once.
                headers.update({"X-Should-Retry":"true", "Retry-After":"1"})
            tell = keyless and code != 504 and not self.gone()
            self.send(code, body, headers)
            if tell:
                # Only a failure written to a client that had not closed starts the window.
                db.told(key)
            return
        m = re.fullmatch(r"/v1/jobs/([0-9a-f-]{36})/cancel", path)
        if m:
            require(data == {})
            return self.send(200, db.cancel(m.group(1)))
        m = re.fullmatch(rf"/v1/accounts/({ACCOUNT_NAME})/(pause|resume)", path)
        if m:
            require(data == {})
            return self.send(200, db.account_control(m.group(1), m.group(2) == "pause"))
        m = re.fullmatch(r"/v1/quota/(musemation)/(pause|resume)", path)
        require(m, "not_found", 404)
        require(data == {})
        return self.send(200, db.control(m.group(1), m.group(2) == "pause"))

    def dispatch(self):
        try:
            user = self.authenticate()
            data = self.read_object() if self.command == "POST" else None
            if self.server.owner:
                return self.route_owner(data)
            return self.route_worker(user, data)
        except Problem as exc:
            return self.fail(exc.status, error_body(exc.status, exc.code, exc.detail, **exc.extra))
        except OSError:
            return
        except Exception:
            return self.fail(500, error_body(500, "internal_error", "Check stored state."))

    do_POST = do_GET = dispatch


def device_once(db, binary):
    model = "musemation"
    offer = db.offer(model, "gadget")
    if not offer["available"]:
        return False
    job, ticket = offer["id"], offer["ticket"]
    item = db.accept(model, job, ticket, "gadget")
    prompt = item["instructions"] + "\n\n" + item["input"]
    wait = min(600, item["deadline"] - int(db.clock()) - gadget.GRACE_SECONDS - 1)
    if wait <= 0:
        state, result = "failed", None
    else:
        try:
            state, result = gadget.ask(binary, job, prompt, wait)
            if state == "completed" and (not result or "\x00" in result):
                state, result = "uncertain", None
        except Exception:
            state, result = "uncertain", None
    receipt = db.finish(model, job, ticket, state, result, "gadget")
    if state == "completed":
        connection_status(db).observe("report", receipt)
    return True


def run(args, home):
    with instance(home), ExitStack() as stack:
        auth = keys(home)
        worker_keys = {label:key for label,key in auth.items() if label != "owner"}
        accounts = tuple(worker_account(label) for label in worker_keys)
        browser_chromium = getattr(args, "browser_chromium", None)
        bridges = {}
        browser_binding = None
        if browser_chromium or getattr(args, "browser_attached", False):
            if accounts != (DEFAULT_ACCOUNT,):
                raise SystemExit("Keep named connector keys in a separate --home from browser accounts.")
            from browser_bridge import BrowserBridge, BrowserError
            from browser_queue import BrowserRunner, binding
            saved = api_product.read_config(home)
            urls = api_product.browser_urls(getattr(args, "browser_url", None) or saved.get("url"),
                                            saved.get("browser_accounts", {}))
            browser_binding = {}
            attached = api_product.session_profiles(saved)
            try:
                for name, url in urls.items():
                    bridge = BrowserBridge(MODELS[0], home, browser_chromium, url=url, account=name,
                                           headless=getattr(args, "browser_headless", False),
                                           **dict([attached[name]] if name in attached else []))
                    stack.callback(bridge.close)
                    bridge._prepare()
                    browser_binding[name] = binding(bridge, MODELS[0], bridge.url)
                    bridges[name] = bridge
            except BrowserError as exc:
                raise SystemExit("Browser setup failed: " + exc.code) from None
        profile = None
        if getattr(args, "omp_profile", False):
            try:
                profile = omp_profile.load(str(home))
            except omp_profile.ProfileError as exc:
                raise SystemExit(str(exc)) from None
            if args.workspace and omp_profile.overlaps(args.workspace, profile.roots):
                # Commands write in the project. Skills they could change are not the owner's any more.
                raise SystemExit("Keep the skill folders apart from the project folder: commands there could "
                                 "change the skills that later assignments follow. Choose other folders.")
        ws = None
        if args.workspace:
            try:
                # Commands never read or change the server's own keys and ledger.
                ws = Workspace(args.workspace, allow_write=args.allow_write, allow_exec=args.allow_exec,
                               sockets=args.exec_sockets, network=args.exec_network,
                               # Commands may run the scripts of the profile's skills, by the paths they use.
                               readable=[*args.exec_read, *(profile.folders() if profile else ())],
                               links=profile.links(str(Path.home().resolve())) if profile else None,
                               protect=[str(home.resolve()), *args.exec_deny])
            except ValueError as exc:
                raise SystemExit(workspace.REASONS.get(str(exc), str(exc))) from None
            stack.callback(ws.close)
        db = Ledger(home / "jobs.sqlite3", gadget=bool(args.muse_gadget), workspace=ws, profile=profile,
                    accounts=accounts, account_cap=getattr(args, "account_cap", None),
                    browser_binding=browser_binding, caps={"musemation":args.muse_cap})
        db.recover_browser()
        if getattr(args, "require_idle", False):
            with db.tx(read_only=True) as conn:
                if conn.execute("SELECT 1 FROM jobs WHERE state IN "
                                "('queued','offered','running') LIMIT 1").fetchone():
                    raise SystemExit("미완료 작업이 있어 자동 시작하지 않습니다.")
        owner = stack.enter_context(Endpoint(args.port, db, {"owner":auth["owner"]}, True,
                                             chat_wait=args.chat_wait,
                                             keyless=getattr(args, "keyless_chat", False),
                                             product=getattr(args, "api_product", False)))
        connector = stack.enter_context(Endpoint(args.worker_port, db, worker_keys,
                                                  False, args.public_host))
        db.recover_gadget()
        if bridges:
            db.browser_runners = {name: BrowserRunner(db, bridge, owner.activity, name)
                                  for name, bridge in bridges.items()}
            for runner in db.browser_runners.values():
                stack.callback(runner.close)
                runner.start()
        for server in (owner, connector):
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            stack.callback(server.shutdown)
        # Registered last, so it runs first on exit: held streams end with an event
        # before the listeners close.
        stack.callback(lambda: (db.halt(), owner.drain(1)))
        if profile:
            info = profile.summary()
            print(f"OMP profile {info['preset']} {info['sha256'][:12]}, {info['skills']} skills", flush=True)
        print(f"Owner 127.0.0.1:{owner.server_port}    Connector 127.0.0.1:{connector.server_port}",
              flush=True)
        while True:
            if args.muse_gadget:
                try:
                    device_once(db, args.muse_gadget)
                except Problem as exc:
                    if exc.code not in ("stale_or_wrong_ticket", "dispatch_paused"):
                        raise
            time.sleep(.5 if args.muse_gadget else 5)


def profile_command(args, home):
    """Build the OMP profile in home, or print its summary or its text."""
    try:
        if args.action == "build":
            if not args.model:
                raise SystemExit("Name the OMP model whose preset to use with --model, such as your OMP "
                                 "default model.")
            kit = os.path.realpath(os.path.expanduser(args.superkit))
            shipped = [os.path.join(kit, "skills")] if os.path.isdir(os.path.join(kit, "skills")) else []
            extra = [p for p in args.skills if os.path.realpath(os.path.expanduser(p)) not in shipped]
            built, skipped, missing = omp_profile.build(str(home), kit, args.model, shipped + extra)
            # A procedure the superkit names but the skills cannot serve is in missing too.
            for folder, why in skipped:
                print("skipped", folder + ":", why, file=sys.stderr)
            for rule in missing:
                print(f"warning: the superkit's {rule} could not be read; the profile goes without it. "
                      "Update Musemation and Duetomation for this superkit.", file=sys.stderr)
            print(json.dumps({**built.summary(), "roots":built.roots}, ensure_ascii=False))
            return
        loaded = omp_profile.load(str(home))
        print(loaded.text if args.action == "text" else
              json.dumps({**loaded.summary(), "roots":loaded.roots}, ensure_ascii=False))
    except omp_profile.ProfileError as exc:
        raise SystemExit(str(exc)) from None


def main():
    os.umask(0o077)
    if os.name != "posix":
        raise SystemExit("Requires macOS or Linux.")
    parser = argparse.ArgumentParser()
    cmds = parser.add_subparsers(dest="command", required=True)
    cmds.add_parser("init", help="Create two local keys and the job ledger once.")
    cmds.add_parser("account-add", help="Provision a private connector key while stopped.").add_argument("account")
    cmds.add_parser("account-remove", help="Remove an idle named account's key while stopped.").add_argument("account")
    profile = cmds.add_parser("omp-profile", help="Build or read the OMP operating profile that connected "
                              "workers receive with each assignment: the installed superkit's model preset, "
                              "its decision procedures and the chosen skills. Building needs bun.")
    profile.add_argument("action", choices=("build", "show", "text"))
    profile.add_argument("--model", help="The OMP model whose preset to render, such as claude-fable-5-2.")
    profile.add_argument("--superkit", default=str(Path.home() / ".omp" / "omp-ulw"),
                         help="The installed OMP superkit extension folder. Its skills folder comes first.")
    profile.add_argument("--skills", action="append", default=[], metavar="FOLDER",
                         help="Another folder of skills, one SKILL.md per subfolder. Repeatable.")
    serve = cmds.add_parser("serve", help="Run both local listeners in the foreground.")
    serve.add_argument("--api-product", action="store_true", help="Enable the 2api model alias and Responses API.")
    serve.add_argument("--browser-chromium", help="Dedicated browser transport executable; use the 2api CLI.")
    serve.add_argument("--browser-url", help="Dedicated provider channel URL.")
    serve.add_argument("--browser-headless", action="store_true", help="Use an already signed-in profile.")
    serve.add_argument("--browser-attached", action="store_true",
                       help="Every browser account uses an already signed-in Aside or Chrome profile; use the 2api CLI.")
    serve.add_argument("--require-idle", action="store_true",
                       help="Refuse startup if the ledger has unfinished jobs.")
    serve.add_argument("--port", type=int, default=int(os.getenv("MUSEMATION_PORT","8089")))
    serve.add_argument("--worker-port", type=int, default=8090)
    serve.add_argument("--workspace", help="Absolute project directory for explicitly scoped jobs.")
    serve.add_argument("--allow-write", action="store_true", help="Permit worker jobs requesting write access.")
    serve.add_argument("--allow-exec", action="store_true",
                       help="Permit worker jobs requesting exec to run commands confined to the project. macOS.")
    serve.add_argument("--exec-sockets", action="store_true",
                       help="Let those commands open sockets on this machine. Other hosts stay unreachable.")
    serve.add_argument("--exec-read", action="append", default=[], metavar="FOLDER",
                       help="An extra folder those commands may read, for tools kept in the home folder. "
                            "Repeatable.")
    serve.add_argument("--exec-deny", action="append", default=[], metavar="FOLDER",
                       help="A folder those commands may neither read nor change, such as another tool's keys "
                            "kept outside the home folder. Repeatable.")
    serve.add_argument("--exec-network", action="store_true",
                       help="Let those commands reach the internet, as fetching skills such as insane-search "
                            "need. They can then send out what they may read.")
    serve.add_argument("--omp-profile", action="store_true",
                       help="Give each received assignment the OMP profile built with omp-profile build, and "
                            "offer skill_read.")
    serve.add_argument("--public-host", type=str.lower, help="Exact DNS name for the HTTPS reverse proxy.")
    serve.add_argument("--chat-wait", type=int, default=30)
    serve.add_argument("--keyless-chat", action="store_true",
                       help="Accept chat completions without Idempotency-Key from stock OpenAI clients. "
                            "Identical requests then join one job or replay its recent answer.")
    serve.add_argument("--account-cap", type=int, help="Optional local dispatch cap for each account per five hours.")
    serve.add_argument("--muse-cap", type=int, help="Optional local dispatch count per rolling five hours.")
    serve.add_argument("--muse-gadget", help="Absolute path to a paired Linux musegadget executable.")
    args = parser.parse_args()
    home = Path(os.getenv("MUSEMATION_HOME") or DEFAULT_HOME).expanduser()
    private(home)
    if args.command == "init":
        with instance(home):
            path = home / "jobs.sqlite3"
            first = not path.exists() and not any(home.glob("*.key"))
            Ledger(path, create=first)
            keys(home, True)
        print("Private keys and job ledger ready in", home)
        return
    if args.command in ("account-add", "account-remove"):
        remove = args.command == "account-remove"
        path = account_key(home, args.account, remove)
        print("Removed worker key" if remove else "Private worker key file", path)
        return
    if args.command == "omp-profile":
        return profile_command(args, home)
    if (not 0 <= args.chat_wait <= 600 or any(c is not None and c < 1 for c in
            (args.muse_cap, args.account_cap)) or args.port == args.worker_port or
            any(p < 1 or p > 65535 for p in (args.port,args.worker_port))):
        parser.error("Check the port, wait or dispatch cap.")
    browser = args.browser_chromium or args.browser_attached
    if browser and (not args.api_product or args.workspace or args.omp_profile):
        parser.error("Browser mode requires --api-product and supports text without workspace or OMP tools.")
    if (args.browser_url or args.browser_headless) and not browser:
        parser.error("Browser options require --browser-chromium.")
    if args.allow_write and not args.workspace:
        parser.error("--allow-write requires --workspace.")
    if args.allow_exec and not args.allow_write:
        parser.error("--allow-exec requires --allow-write: a command can change files.")
    if (args.exec_sockets or args.exec_network or args.exec_read or args.exec_deny) and not args.allow_exec:
        parser.error("--exec-sockets, --exec-network, --exec-read and --exec-deny require --allow-exec.")
    if args.workspace:
        root = Path(args.workspace)
        if not root.is_absolute() or not root.is_dir() or root.is_symlink():
            parser.error("Choose an existing absolute project directory without a symlink.")
        if os.path.realpath(root) != os.path.normpath(root):
            parser.error("Pass the resolved path without symlinked folders: " + os.path.realpath(root))
        forbidden = (home.resolve(), Path(__file__).resolve().parent)
        if any(root.resolve() == p or root.resolve() in p.parents or p in root.resolve().parents
               for p in forbidden):
            parser.error("Keep the project separate from the server source and its private storage.")
    if args.public_host and not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,251}[a-z0-9]",args.public_host):
        parser.error("Pass the exact DNS name, without a scheme or port.")
    if args.muse_gadget is not None and browser:
        parser.error("Select one transport: browser or gadget.")
    if args.muse_gadget is not None and args.omp_profile:
        parser.error("The device path takes text only. Use --omp-profile in connector mode.")
    if args.muse_gadget is not None and args.workspace:
        parser.error("The device path does not support workspace tools. Use connector mode.")
    if args.muse_gadget is not None and not (sys.platform.startswith("linux") and
            os.path.isabs(args.muse_gadget) and os.path.isfile(args.muse_gadget)
            and os.access(args.muse_gadget, os.X_OK)):
        parser.error("Expected a paired absolute Linux CLI path.")
    def stop(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)
    # Closing the terminal stops the server the same way, so a running command ends first.
    signal.signal(signal.SIGHUP, stop)
    try:
        run(args, home)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
