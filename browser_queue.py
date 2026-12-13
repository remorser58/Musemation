"""One non-retrying browser worker per account over the shared job ledger."""
import hashlib
import json
import threading
import time
from ledger import MODELS, FINAL, DEFAULT_ACCOUNT, Problem, digest


def binding(bridge, provider, url):
    attached = getattr(bridge, "attached", None)
    if attached:
        # An already signed-in profile has no directory of ours. Its browser and ID name the place.
        value = [provider, *attached, url or ""]
    else:
        profile = bridge.profile_path
        info = profile.stat()
        value = [provider, str(profile.resolve()), info.st_dev, info.st_ino, url or ""]
    return hashlib.sha256(json.dumps(value, separators=(",", ":")).encode()).hexdigest()


class BrowserRunner:
    def __init__(self, db, bridge, activity=None, account=DEFAULT_ACCOUNT):
        self.db, self.bridge, self.activity = db, bridge, activity
        self.provider = MODELS[0]
        self.account = account
        self.route = db.routes[self.provider]
        self.profile_identity = binding(bridge, self.provider, None)
        self.stop = threading.Event()
        self._lock = threading.Lock()
        self._state = {"ready": False, "code": "browser_starting", "provider": self.provider,
                       "transport": "browser"}
        self._active_cancel = None
        self._reply_seen_at = None
        self._thread = None

    def status(self):
        with self._lock:
            result = dict(self._state)
            result["reply_seen_at"] = self._reply_seen_at
        result["transport"] = "browser"
        result["session"] = "existing_profile" if getattr(self.bridge, "attached", None) else "dedicated_profile"
        return result

    def _set(self, state):
        # Keep only documented metadata. No page content, prompt, token, ticket or raw diagnostics.
        safe = {k: v for k, v in state.items() if k in (
            "ready", "code", "provider", "transport", "context", "account_identity_verified",
            "restart_required")}
        safe["checked_at"] = int(time.time())
        with self._lock:
            self._state = safe

    def start(self):
        if self._thread is not None:
            raise RuntimeError("Browser runner already started")
        self._thread = threading.Thread(target=self._loop, name="2api-browser-" + self.account, daemon=True)
        self._thread.start()
        return self

    def _monitor(self, job_id, proof, cancelled, done):
        while not done.wait(.2):
            try:
                allowed = not self.stop.is_set() and not self.db.stop.is_set() and self.db._may_run(job_id, proof)
            except Exception:
                allowed = False
            if not allowed:
                cancelled.set()
                return

    def once(self):
        if binding(self.bridge, self.provider, None) != self.profile_identity:
            self._set({"ready": False, "code": "browser_profile_changed", "provider": self.provider})
            return False
        state = self.bridge.status()
        if state.get("code") == "browser_window_hidden" and self.db.waiting(self.provider, self.route, self.account):
            # A browser stops a page it shows nowhere. With a job to do, the window is put where it
            # shows, when that takes nothing from its owner.
            state = self.bridge.sight()
        if state.get("restart_required") and not self.stop.is_set() and not self.db.stop.is_set():
            quota, accounts = self.db.dispatch_status(self.provider)
            if not quota["paused"] and not accounts[self.account]["paused"]:
                state = self.bridge.restart()
        self._set(state)
        if not state.get("ready") or self.stop.is_set() or self.db.stop.is_set():
            return False
        offer = self.db.offer(self.provider, self.route, self.account)
        if not offer["available"]:
            return False
        uid, ticket = offer["id"], offer["ticket"]
        # accept commits running + accepted_at and clears the queued prompt before UI input can begin.
        item = self.db.accept(self.provider, uid, ticket, self.route, self.account)
        cancelled, done = threading.Event(), threading.Event()
        self._active_cancel = cancelled
        proof = digest(ticket)
        monitor = threading.Thread(target=self._monitor, args=(uid, proof, cancelled, done), daemon=True)
        monitor.start()
        self._set({**state, "ready": False, "code": "provider_busy"})
        try:
            if self.stop.is_set() or self.db.stop.is_set() or not self.db._may_run(uid, proof):
                cancelled.set()
                outcome, output = "uncertain", None
            else:
                # Never more than the job has left: a turn that ends unsent must say so before the deadline does.
                wait = max(1, min(600, item["deadline"] - self.db.clock()))
                try:
                    outcome, output = self.bridge.ask(uid, item["instructions"] + "\n\n" + item["input"],
                                                      wait, cancel_event=cancelled)
                except Exception:
                    # Once the turn has entered the transport an exception cannot prove non-delivery.
                    outcome, output = "uncertain", None
                if cancelled.is_set() and outcome == "completed":
                    outcome, output = "uncertain", None
            if outcome not in ("completed", "failed", "uncertain", "quota_exhausted", "login_required"):
                outcome, output = "uncertain", None
            if outcome != "completed":
                output = None
            try:
                result = self.db.finish(self.provider, uid, ticket, outcome, output, self.route,
                                        self.account)
                if outcome == "completed":
                    with self._lock:
                        self._reply_seen_at = int(self.db.clock())
                if self.activity is not None and outcome == "completed":
                    self.activity.observe("report", result, self.account)
            except Problem:
                # Cancellation or approval revocation wins. Never overwrite that outcome.
                if self.db.get(uid)["state"] not in FINAL:
                    raise
            return True
        finally:
            done.set()
            monitor.join(1)
            self._active_cancel = None

    # Seconds between two looks at the queue: after a turn, and with nothing to do.
    BUSY, IDLE = .25, 2

    def _loop(self):
        while not self.stop.is_set() and not self.db.stop.is_set():
            seen = self.db.arrivals()
            try:
                worked = self.once()
                delay = self.BUSY if worked else self.IDLE
            except Problem as exc:
                self._set({"ready": False, "code": exc.code, "provider": self.provider})
                delay = self.IDLE
            except Exception:
                self._set({"ready": False, "code": "browser_unavailable", "provider": self.provider})
                delay = 5
            # A job stored since `seen` was read ends the wait. It does not sit out a whole look.
            self.db.await_arrival(seen, delay, self.stop.is_set)

    def close(self):
        self.stop.set()
        self.db.rouse()
        if self._active_cancel is not None:
            self._active_cancel.set()
        if self._thread is not None:
            self._thread.join(3)
        self.bridge.close()
        if self._thread is not None:
            self._thread.join(3)
