"""Durable browser-lane fences. Every provider answer is an explicit local fixture."""
from pathlib import Path
import tempfile
import threading
import unittest

from ledger import MODELS, DEFAULT_ACCOUNT, Ledger, Problem
from browser_queue import BrowserRunner, binding
import api_product

MODEL = MODELS[0]
BINDING = "a" * 64


class FixtureBridge:
    def __init__(self, home):
        self.profile_path = home / "profile"
        self.profile_path.mkdir(mode=0o700)
        self.calls = []
        self.closed = False
        self.restart_count = 0
        self.on_ask = None
        self.result = ("completed", "local fixture 한국어")
        self.code = "ready"

    def status(self):
        return {"ready": not self.closed, "code": self.code, "provider": MODEL,
                "transport": "browser", "restart_required": self.closed}

    def ask(self, job_id, prompt, timeout, cancel_event=None):
        self.calls.append((job_id, prompt, timeout))
        if self.on_ask:
            return self.on_ask(job_id, prompt, cancel_event)
        return self.result

    def restart(self):
        self.restart_count += 1
        self.closed = False
        return self.status()

    def close(self):
        self.closed = True


class BrowserQueueTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.path = self.home / "jobs.sqlite3"
        self.db = self.open(create=True)
        if hasattr(self.db, "set_plan_consent"):
            self.db.set_plan_consent(True)
        self.bridge = FixtureBridge(self.home)
        self.runner = BrowserRunner(self.db, self.bridge)
        self.db.browser_runner = self.runner
        self.task = {"model": MODEL, "prompt": "literal fixture question"}

    def open(self, **options):
        return Ledger(self.path, browser_binding=BINDING, **options)

    def submit(self, key="fixture"):
        return self.db.submit(key, self.task)[0]

    def test_accept_is_durable_before_provider_call_and_completion_replays(self):
        job = self.submit()
        def inspect(uid, prompt, cancelled):
            restarted = self.open()
            self.assertEqual(restarted.get(uid)["state"], "running")
            with restarted.tx(read_only=True) as conn:
                row = conn.execute("SELECT prompt,accepted_at FROM jobs WHERE id=?", (uid,)).fetchone()
                self.assertIsNone(row["prompt"])
                self.assertIsNotNone(row["accepted_at"])
            self.assertIn(self.task["prompt"], prompt)
            return "completed", "durable fixture result"
        self.bridge.on_ask = inspect
        self.assertTrue(self.runner.once())
        self.assertEqual(self.db.get(job["id"])["output"], "durable fixture result")
        replay, fresh = self.db.submit("fixture", self.task)
        self.assertFalse(fresh)
        self.assertEqual(replay["id"], job["id"])
        self.assertFalse(self.runner.once())
        self.assertEqual(len(self.bridge.calls), 1)
        self.assertTrue(api_product.readiness(self.db)["provider_live_verified"])

    def test_different_profile_and_connector_queues_are_not_consumed(self):
        old = Ledger(self.path)
        old_job = old.submit("connector", self.task)[0]
        other = Ledger(self.path, browser_binding="b" * 64)
        other_job = other.submit("other-profile", self.task)[0]
        self.assertFalse(self.runner.once())
        own = self.submit("current")
        self.assertTrue(self.runner.once())
        self.assertEqual(self.db.get(old_job["id"])["state"], "queued")
        self.assertEqual(self.db.get(other_job["id"])["state"], "queued")
        self.assertEqual(self.bridge.calls[0][0], own["id"])
        replay, fresh = self.db.submit("connector", self.task)
        self.assertFalse(fresh)
        self.assertEqual(replay["id"], old_job["id"])

    def test_running_browser_restart_is_uncertain_and_requires_owner_resume(self):
        job = self.submit()
        reservation = self.db.offer(MODEL, self.db.routes[MODEL])
        self.db.accept(MODEL, job["id"], reservation["ticket"], self.db.routes[MODEL])
        restarted = self.open()
        restarted.recover_browser()
        self.assertEqual(restarted.get(job["id"])["state"], "uncertain")
        self.assertEqual(restarted.quota()[MODEL]["paused"], "uncertain")
        self.assertFalse(BrowserRunner(restarted, self.bridge).once())
        self.assertEqual(self.bridge.calls, [])

    def test_active_connector_prevents_browser_transition(self):
        connector = Ledger(self.path)
        job = connector.submit("old-active", self.task)[0]
        offer = connector.offer(MODEL)
        connector.accept(MODEL, job["id"], offer["ticket"])
        with self.assertRaisesRegex(RuntimeError, "connector/device"):
            self.db.recover_browser()
        self.assertEqual(connector.get(job["id"])["state"], "running")

    def test_cancellation_during_send_wins_and_requires_resume_before_restart(self):
        job = self.submit()
        def waiting(uid, prompt, cancelled):
            self.db.cancel(uid)
            self.assertTrue(cancelled.wait(2))
            self.bridge.closed = True
            return "uncertain", None
        self.bridge.on_ask = waiting
        self.assertTrue(self.runner.once())
        self.assertEqual(self.db.get(job["id"])["state"], "cancelled")
        self.runner.once()
        self.assertEqual(self.bridge.restart_count, 0)
        self.db.control(MODEL, False)
        self.bridge.on_ask = None
        second = self.submit("new-owner-request")
        self.assertTrue(self.runner.once())
        self.assertEqual(self.bridge.restart_count, 1)
        self.assertEqual(self.db.get(second["id"])["state"], "completed")
        self.assertEqual([call[0] for call in self.bridge.calls], [job["id"], second["id"]])

    def test_cancelled_queued_job_never_calls_provider(self):
        job = self.submit()
        self.db.cancel(job["id"])
        self.assertFalse(self.runner.once())
        self.assertEqual(self.bridge.calls, [])

    def test_driver_exception_is_uncertain_and_not_retried(self):
        job = self.submit()
        def disconnected(*args):
            raise OSError("fixture disconnect after a possible click")
        self.bridge.on_ask = disconnected
        self.assertTrue(self.runner.once())
        self.assertEqual(self.db.get(job["id"])["state"], "uncertain")
        self.assertFalse(self.runner.once())
        self.assertEqual(len(self.bridge.calls), 1)

    def test_login_not_ready_does_not_accept_job(self):
        job = self.submit()
        self.bridge.closed = True
        self.db.control(MODEL, True)
        self.assertFalse(self.runner.once())
        self.assertEqual(self.db.get(job["id"])["state"], "queued")
        self.assertEqual(self.bridge.calls, [])

    def test_named_account_is_rejected_and_connector_still_allows_it(self):
        named = self.open(accounts=(DEFAULT_ACCOUNT, "team"))
        with self.assertRaises(Problem) as caught:
            named.submit("named", {**self.task, "account": "team"})
        self.assertEqual(caught.exception.code, "browser_account_unsupported")
        connector = Ledger(self.path, accounts=(DEFAULT_ACCOUNT, "team"))
        job, _ = connector.submit("connector-named", {**self.task, "account": "team"})
        offer = connector.offer(MODEL, account="team")
        self.assertEqual(offer["id"], job["id"])

    def test_browser_has_no_workspace_grant(self):
        with self.assertRaises(Problem) as caught:
            self.db.submit("read", {**self.task, "workspace": "read"})
        self.assertEqual(caught.exception.code, "workspace_disabled")
        self.assertEqual(self.bridge.calls, [])

    def test_route_identity_binds_provider_profile_and_url(self):
        a = binding(self.bridge, MODEL, "https://example.test/channel/a")
        self.assertEqual(a, binding(self.bridge, MODEL, "https://example.test/channel/a"))
        self.assertNotEqual(a, binding(self.bridge, MODEL, "https://example.test/channel/b"))
        old = self.bridge.profile_path
        old.rename(old.with_name("old-profile"))
        old.mkdir(mode=0o700)
        self.assertNotEqual(a, binding(self.bridge, MODEL, "https://example.test/channel/a"))

    def test_health_readiness_never_infers_response_from_ready_dom(self):
        self.runner._set(self.bridge.status())
        ready = api_product.readiness(self.db)
        self.assertTrue(ready["ready"])
        self.assertFalse(ready["provider_live_verified"])
        self.assertIsNone(ready["reply_seen_at"])


if __name__ == "__main__":
    unittest.main()

