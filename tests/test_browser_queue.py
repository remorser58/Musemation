"""Durable browser-lane fences. Every provider answer is an explicit local fixture."""
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import tempfile
import threading
import time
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
        self.sights, self.in_sight = 0, True

    def status(self):
        return {"ready": not self.closed and self.code == "ready", "code": self.code, "provider": MODEL,
                "transport": "browser", "restart_required": self.closed}

    def sight(self):
        self.sights += 1
        if self.in_sight:
            self.code = "ready"
        return self.status()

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
        self.db.browser_runners = {DEFAULT_ACCOUNT: self.runner}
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

    def test_a_turn_is_given_no_more_time_than_its_job_has_left(self):
        job = self.submit()
        before = time.time()
        self.assertTrue(self.runner.once())
        # A turn that ends unsent has to say so before the deadline ends it as uncertain.
        self.assertLessEqual(self.bridge.calls[0][2], self.db.get(job["id"])["deadline"] - before)

    def test_a_window_that_shows_nowhere_is_put_in_sight_only_for_a_job(self):
        self.bridge.code = "browser_window_hidden"
        self.assertFalse(self.runner.once())
        self.assertEqual((self.bridge.sights, self.runner.status()["code"]), (0, "browser_window_hidden"))
        job = self.submit()
        # Where the window cannot be shown the job waits, untouched, and the status says why.
        self.bridge.in_sight = False
        self.assertFalse(self.runner.once())
        self.assertEqual((self.bridge.sights, self.bridge.calls), (1, []))
        self.assertEqual((self.db.get(job["id"])["state"], self.runner.status()["code"]), ("queued", "browser_window_hidden"))
        self.bridge.in_sight = True
        self.assertTrue(self.runner.once())
        self.assertEqual((self.bridge.sights, len(self.bridge.calls)), (2, 1))
        self.assertEqual(self.db.get(job["id"])["state"], "completed")
        # A paused route has no job to hand out, so nothing moves.
        self.bridge.code = "browser_window_hidden"
        self.submit("held")
        self.db.control(MODEL, True)
        self.assertFalse(self.runner.once())
        self.assertEqual(self.bridge.sights, 2)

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

    def test_attached_session_identity_is_its_browser_profile_and_not_a_directory(self):
        url = "https://example.test/channel/a"
        dedicated = binding(self.bridge, MODEL, url)
        self.bridge.attached = ("aside", "11111111-2222-4333-8444-555555555555")
        attached = binding(self.bridge, MODEL, url)
        self.assertNotEqual(attached, dedicated)
        # The identity of an Aside session is what it was before Chrome sessions existed.
        self.assertEqual(attached, hashlib.sha256(json.dumps(
            [MODEL, "aside", "11111111-2222-4333-8444-555555555555", url], separators=(",", ":")).encode()).hexdigest())
        self.bridge.profile_path.rmdir()
        self.assertEqual(attached, binding(self.bridge, MODEL, url))
        self.assertNotEqual(attached, binding(self.bridge, MODEL, "https://example.test/channel/b"))
        seen = {attached}
        for other in (("aside", "66666666-7777-4888-8999-000000000000"), ("chrome", "Profile 7"), ("chrome", "Profile 8")):
            self.bridge.attached = other
            seen.add(binding(self.bridge, MODEL, url))
        self.assertEqual(len(seen), 4)

    def test_idle_worker_takes_a_stored_job_without_waiting_for_its_next_look(self):
        asked, idle = threading.Event(), threading.Event()
        self.bridge.on_ask = lambda *_: asked.set() or ("completed", "local fixture")
        wait = self.db.await_arrival

        def waiting(seen, timeout, stopped):
            idle.set()
            wait(seen, timeout, stopped)

        self.db.await_arrival = waiting
        # A look this far apart fails the test by timeout unless the stored job itself wakes the worker.
        self.runner.IDLE = 3600
        self.runner.start()
        self.addCleanup(self.runner.close)
        self.assertTrue(idle.wait(5))
        job = self.submit()
        self.assertTrue(asked.wait(5))
        self.assertEqual(self.db.get(job["id"], wait=5)["state"], "completed")
        self.runner.close()
        self.assertFalse(self.runner._thread.is_alive())

    def test_health_readiness_never_infers_response_from_ready_dom(self):
        self.runner._set(self.bridge.status())
        ready = api_product.readiness(self.db)
        self.assertTrue(ready["ready"])
        self.assertFalse(ready["provider_live_verified"])
        self.assertIsNone(ready["reply_seen_at"])


class PoolTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.path = self.home / "jobs.sqlite3"
        self.bindings = {DEFAULT_ACCOUNT:BINDING, "blue":"b" * 64}
        self.db = Ledger(self.path, create=True, browser_binding=self.bindings)
        if hasattr(self.db, "set_plan_consent"):
            self.db.set_plan_consent(True)
        self.runners = {}
        for name in self.bindings:
            directory = self.home / name
            directory.mkdir()
            worker = BrowserRunner(self.db, FixtureBridge(directory), account=name)
            worker._set(worker.bridge.status())
            self.runners[name] = worker
        self.db.browser_runners = self.runners
        self.first, self.blue = self.runners.values()
        self.task = {"model":MODEL, "prompt":"pool fixture"}

    def test_pool_names_how_each_account_is_signed_in(self):
        view = api_product.readiness(self.db)["browser_accounts"]
        self.assertEqual({state["session"] for state in view.values()}, {"dedicated_profile"})
        self.assertEqual(api_product.capabilities(self.db)["browser_session"], "dedicated_profile")
        self.blue.bridge.attached = ("chrome", "Profile 7")
        view = api_product.readiness(self.db)["browser_accounts"]
        self.assertEqual((view["default"]["session"], view["blue"]["session"]),
                         ("dedicated_profile", "existing_profile"))
        self.assertEqual(api_product.capabilities(self.db)["browser_session"], "existing_profile")

    def test_parallel_workers_accept_distinct_jobs_and_replay_is_not_redispatched(self):
        jobs = [self.db.submit(str(i), self.task)[0] for i in range(2)]
        together = threading.Barrier(2)

        def finish(uid, prompt, cancelled):
            together.wait(timeout=4)
            return "completed", uid

        for runner in self.runners.values():
            runner.bridge.on_ask = finish
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(list(pool.map(lambda worker: worker.once(), self.runners.values())), [True, True])
        for i, job in enumerate(jobs):
            replay, fresh = self.db.submit(str(i), self.task)
            self.assertFalse(fresh)
            self.assertEqual(replay["output"], job["id"])
            self.assertEqual(self.runners[replay["account"]].bridge.calls[0][0], job["id"])
        for worker in self.runners.values():
            self.assertFalse(worker.once())
            self.assertEqual(len(worker.bridge.calls), 1)

    def test_only_the_selected_profile_can_receive_or_complete_a_pin(self):
        task = {**self.task, "account":"blue"}
        job, _ = self.db.submit("pinned", task)
        self.assertFalse(self.first.once())
        self.db.account_control("blue", True)
        self.assertFalse(self.blue.once())
        self.assertTrue(api_product.readiness(self.db)["ready"])
        self.first._set({"ready":False, "code":"login_required"})
        status = api_product.readiness(self.db)
        self.assertFalse(status["ready"])
        self.assertEqual(status["browser_accounts"]["blue"]["code"], "manual")
        self.db.account_control("blue", False)
        self.assertTrue(api_product.readiness(self.db)["ready"])
        self.assertTrue(self.blue.once())
        self.assertEqual(self.db.get(job["id"])["account"], "blue")
        self.assertEqual(self.first.bridge.calls, [])
        self.assertEqual(self.db.quota()[MODEL]["local_dispatches_5h"], 1)

    def test_uncertain_turn_never_moves_and_only_its_worker_is_held(self):
        job, _ = self.db.submit("unknown", self.task)
        self.blue.bridge.result = ("uncertain", None)
        self.assertTrue(self.blue.once())
        self.blue.bridge.closed = True
        self.assertFalse(self.blue.once())
        self.assertEqual(self.blue.bridge.restart_count, 0)
        replay, fresh = self.db.submit("unknown", self.task)
        self.assertFalse(fresh)
        self.assertEqual((replay["id"], replay["state"], replay["account"]), (job["id"], "uncertain", "blue"))
        self.assertFalse(self.first.once())
        other, _ = self.db.submit("separate", self.task)
        self.assertTrue(self.first.once())
        self.assertEqual(self.first.bridge.calls[0][0], other["id"])
        self.assertEqual(len(self.blue.bridge.calls), 1)

    def test_replaced_profile_never_claims_the_earlier_pool_job(self):
        job, _ = self.db.submit("bound", {**self.task, "account":"blue"})
        profile = self.blue.bridge.profile_path
        profile.rename(profile.with_name("previous"))
        profile.mkdir(mode=0o700)
        self.assertFalse(self.blue.once())
        self.assertEqual(self.blue.status()["code"], "browser_profile_changed")
        self.assertEqual(self.db.get(job["id"])["state"], "queued")
        self.assertFalse(self.first.once())
        self.assertEqual(self.blue.bridge.calls, [])

    def test_recovery_preserves_pool_identity_and_does_not_move_queued_text(self):
        original = self.db.routes[MODEL]
        self.assertEqual(Ledger(self.path, browser_binding={DEFAULT_ACCOUNT:BINDING}).routes[MODEL],
                         "browser:" + BINDING)
        job, _ = self.db.submit("running", {**self.task, "account":"blue"})
        offer = self.db.offer(MODEL, original, "blue")
        self.db.accept(MODEL, job["id"], offer["ticket"], original, "blue")
        queued, _ = self.db.submit("queued", self.task)
        reopened = Ledger(self.path, browser_binding=dict(reversed(list(self.bindings.items()))))
        self.assertEqual(reopened.routes[MODEL], original)
        reopened.recover_browser()
        usage, by_account = reopened.dispatch_status(MODEL)
        self.assertIsNone(usage["paused"])
        self.assertEqual(by_account["blue"]["paused"], "uncertain")
        self.assertEqual(reopened.get(job["id"])["state"], "uncertain")
        changed = Ledger(self.path, browser_binding={**self.bindings, "blue":"c" * 64})
        self.assertFalse(changed.offer(MODEL, changed.routes[MODEL])["available"])
        self.assertEqual(changed.quota()[MODEL]["different_transport_queued"], 1)
        self.assertEqual(reopened.offer(MODEL, original)["id"], queued["id"])


if __name__ == "__main__":
    unittest.main()

