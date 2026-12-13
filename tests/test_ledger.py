import concurrent.futures as cf
import sqlite3
import tempfile
import threading
from pathlib import Path
import unittest

from ledger import Ledger, Problem, digest
from worker import invoke


class LedgerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "db"
        self.now = 200000
        self.model = "musemation"
        self.db = self.restart(create=True)
        self.task = dict(model=self.model, prompt="한 글자", role="reviewer", ttl_seconds=300)

    def restart(self, **kw):
        return Ledger(self.path, clock=lambda:self.now, **kw)

    def submit(self, key="one", **kw):
        return self.db.submit(key, {**self.task, **kw})[0]["id"]

    def reserve(self, model=None):
        a = self.db.offer(model or self.model)
        self.assertTrue(a["available"])
        self.assertNotIn("input", a)
        return a["id"], a["ticket"]

    def test_an_older_ledger_gains_the_grant_column_and_the_run_table(self):
        job = self.submit()
        raw = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(raw.close)
        raw.execute("ALTER TABLE jobs DROP COLUMN exec")  # as a release before commands left it
        raw.execute("DROP TABLE runs")
        self.db = self.restart()
        self.assertEqual(self.db.get(job)["workspace"], "none")
        self.assertEqual(self.db.runs(job), {"object":"list", "data":[], "next_after":0, "more":False})
        self.assertEqual(self.submit(), job)  # the same key and request still match their record
        self.assertEqual(raw.execute("PRAGMA user_version").fetchone()[0], 2)
        self.db = self.restart()  # and a second start changes nothing
        self.assertEqual([r[1] for r in raw.execute("PRAGMA table_info(jobs)")].count("exec"), 1)
        with self.assertRaisesRegex(Problem, "job not found"):
            self.db.runs("0" * 36)

    def test_a_command_may_go_on_only_while_its_job_runs_in_time_and_unpaused(self):
        self.submit(role="worker")
        job, ticket = self.reserve()
        stored = digest(ticket)
        self.assertFalse(self.db._may_run(job, stored))  # offered, not running
        self.db.accept(self.model, job, ticket)
        self.assertTrue(self.db._may_run(job, stored))
        self.assertFalse(self.db._may_run(job, digest("another ticket")))
        self.assertFalse(self.db._may_run("0" * 36, stored))
        self.db.control(self.model, True)
        self.assertFalse(self.db._may_run(job, stored))
        self.db.control(self.model, False)
        self.assertTrue(self.db._may_run(job, stored))
        self.now += 299
        self.assertTrue(self.db._may_run(job, stored))
        self.now += 1  # the deadline itself
        self.assertFalse(self.db._may_run(job, stored))

    def test_repeat_across_restart_and_mismatched_payload(self):
        job = self.submit()
        self.db = self.restart()
        self.assertEqual(self.submit(),job)
        for mod in ({"prompt":"other"}, {"ttl_seconds":5}, {"role":"worker"}):
            with self.assertRaisesRegex(Problem, "idempotency conflict"):
                self.submit(**mod)

    def test_concurrent_submit_claim_accept_and_replay(self):
        with cf.ThreadPoolExecutor(max_workers=8) as ex:
            jobs = list(ex.map(lambda _:self.submit(), range(18)))
            self.assertEqual(len(set(jobs)),1)
            offers = list(ex.map(lambda _:self.db.offer(self.model), range(10)))
            available = [a for a in offers if a["available"]]
            self.assertEqual(len(available),1)
            args = (self.model, jobs[0], available[0]["ticket"])
            def receive(_):
                try:
                    return self.db.accept(*args)["input"]
                except Problem:
                    return None
            answers = list(ex.map(receive,range(10)))
            self.assertEqual([a for a in answers if a], [self.task["prompt"]])
            self.assertEqual(self.db.quota()[self.model]["local_dispatches_5h"],1)
            self.db.finish(*args, "completed","답변")
            self.db = self.restart()
            self.assertTrue(self.db.finish(*args, "completed","답변")["replay"])
            with self.assertRaises(Problem):
                self.db.finish(*args, "completed","stale")
            self.assertEqual(self.db.get(self.submit())["output"],"답변")

    def test_ticket_expiry_and_cancellation(self):
        job = self.submit()
        old = self.reserve()
        self.now += 121
        new = self.reserve()
        self.assertNotEqual(new, old)
        with self.assertRaises(Problem):
            self.db.accept(self.model, *old)
        self.assertFalse(self.db.cancel(job)["dispatch_started"])
        with self.assertRaises(Problem):
            self.db.accept(self.model, *new)
        self.assertEqual(self.db.get(job)["state"],"cancelled")
        self.assertFalse(self.db.quota()[self.model]["paused"])

    def test_late_response_fenced_even_after_restart(self):
        for i, final in enumerate(("uncertain", "cancelled")):
            job = self.submit(str(i))
            args = (self.model, *self.reserve())
            self.db.accept(*args)
            if final == "uncertain":
                self.now += 300
            else:
                self.db.cancel(job)
            self.db = self.restart()
            with self.assertRaises(Problem):
                self.db.finish(*args,"completed","late")
            self.assertEqual(self.db.get(job)["state"],final)
            self.assertEqual(self.db.offer(self.model)["reason"],"uncertain")
            self.assertEqual(self.db.quota()[self.model]["paused"],"uncertain")
            self.db.control(self.model, False)

    def test_no_auto_retry_on_exhaustion_or_login(self):
        for state in ("quota_exhausted","login_required","uncertain"):
            job = self.submit(state)
            args = (self.model,*self.reserve())
            self.db.accept(*args)
            self.db.finish(*args,state)
            self.assertEqual(self.db.get(job)["state"],state)
            self.assertEqual(self.submit(state),job)
            self.assertEqual(self.db.offer(self.model)["reason"],state)
            with self.assertRaises(Problem):
                self.submit("other")
            with self.assertRaises(Problem):
                self.db.offer("foreign")
            self.db.control(self.model, False)
            self.assertFalse(self.db.offer(self.model)["available"])

    def test_roles_cross_worker_and_invalid_success(self):
        job = self.submit()
        _, ticket = self.reserve()
        with self.assertRaises(Problem):
            self.db.accept("foreign",job,ticket)
        with self.assertRaises(Problem):
            invoke(self.db,self.model,"receive",dict(id=job,ticket=ticket,transport="connector"))
        with self.assertRaises(Problem):
            self.db.finish(self.model,job,ticket,"completed","premature")
        task = self.db.accept(self.model,job,ticket)
        self.assertEqual(task["role"],"reviewer")
        for model, outcome, text in (("foreign","completed","wrong"),(self.model,"completed","  "),
                                     (self.model,"failed","invalid"),(self.model,"completed","글"*22000)):
            with self.assertRaises(Problem):
                self.db.finish(model,job,ticket,outcome,text)
        self.assertEqual(self.db.get(job)["state"],"running")

    def test_local_cap_counts_only_dispatches(self):
        self.db = self.restart(caps={self.model:1})
        self.submit()
        self.submit("queued",ttl_seconds=20000)
        args = (self.model,*self.reserve())
        self.assertEqual(self.db.quota()[self.model]["local_dispatches_5h"],0)
        self.db.accept(*args)
        self.db.finish(*args,"completed","ok")
        self.assertEqual(self.db.offer(self.model)["reason"], "local_dispatch_cap")
        self.assertEqual(self.db.control(self.model,False)["paused"],"local_dispatch_cap")
        self.now += 18000
        self.assertTrue(self.db.offer(self.model)["available"])
        self.assertIsNone(self.db.quota()[self.model]["remote_remaining"])

    def test_manual_pause_receipt_not_delivered(self):
        self.submit()
        args = (self.model,*self.reserve())
        self.db.control(self.model,True)
        with self.assertRaisesRegex(Problem,"dispatch paused"):
            self.db.accept(*args)
        self.now += 300
        self.assertEqual(self.db.get(args[1])["state"],"expired")
        self.assertEqual(self.db.quota()[self.model]["local_dispatches_5h"],0)

    def test_mode_pin_and_gadget_restart(self):
        self.submit("old",model=self.model)
        self.db = self.restart(gadget=True)
        self.assertFalse(self.db.offer(self.model, "gadget")["available"])
        self.assertEqual(self.db.quota()[self.model]["different_transport_queued"],1)
        job = self.submit("new",model=self.model)
        self.assertEqual(job,self.submit("new",model=self.model))
        offer = self.db.offer(self.model,"gadget")
        self.db.accept(self.model,job,offer["ticket"],"gadget")
        self.db = self.restart(gadget=True)
        self.db.recover_gadget()
        self.assertEqual(self.db.get(job)["state"],"uncertain")
        self.assertEqual(self.db.quota()[self.model]["paused"],"uncertain")

    def test_bounds(self):
        for mod in ({"ttl_seconds":False},{"ttl_seconds":1},{"ttl_seconds":86401},
                    {"model":"other"},{"role":"admin"},{"prompt":"a"*32769},
                    {"extra":"unknown"},{"prompt":None}):
            with self.assertRaises(Problem):
                self.submit(**mod)
        with self.assertRaises(Problem):
            self.submit("two words")
        self.assertEqual(self.db.offer(self.model)["reason"],"empty")

    def test_loss_of_database_is_not_a_reset(self):
        self.submit()
        self.path.unlink()
        with self.assertRaises(RuntimeError):
            self.restart()
        self.assertFalse(self.path.exists())
        with self.assertRaises(RuntimeError):
            self.submit("again")
        self.path.touch(0o600)
        with self.assertRaises(RuntimeError):
            self.restart()

    def test_in_flight_connector_rejects_transport_switch(self):
        job = self.submit(model=self.model)
        args = (self.model,*self.reserve(self.model))
        self.db.accept(*args)
        with self.assertRaises(RuntimeError):
            self.restart(gadget=True).recover_gadget()
        self.db.finish(*args,"completed","ok")
        self.restart(gadget=True).recover_gadget()
        self.assertEqual(self.db.get(job)["output"],"ok")

    def test_no_workspace_in_device_mode(self):
        self.db = self.restart(gadget=True)
        with self.assertRaisesRegex(Problem,"workspace disabled"):
            self.submit(workspace="read")

    def test_waiting_tells_what_offer_would_hand_out_and_reserves_nothing(self):
        self.assertFalse(self.db.waiting(self.model))
        job = self.submit()
        self.assertTrue(self.db.waiting(self.model))
        self.assertTrue(self.db.waiting(self.model))
        self.assertEqual(self.db.get(job)["state"], "queued")
        self.db.control(self.model, True)
        self.assertFalse(self.db.waiting(self.model))
        self.db.control(self.model, False)
        uid, ticket = self.reserve()
        # Its one account holds that job now, and the next waits behind it.
        self.submit("two")
        self.assertFalse(self.db.waiting(self.model))
        self.db.accept(self.model, uid, ticket)
        self.db.finish(self.model, uid, ticket, "completed", "done")
        self.assertTrue(self.db.waiting(self.model))
        with self.assertRaises(Problem) as refused:
            self.db.waiting(self.model, "browser")
        self.assertEqual(refused.exception.code, "inactive_transport")

    def test_get_refreshes_only_expired_offers(self):
        job = self.submit()
        self.reserve()
        self.assertEqual(self.db.get(job)["state"],"offered")
        self.now += 120
        self.assertEqual(self.db.get(job)["state"],"queued")
        self.now += 180
        self.assertEqual(self.db.get(job)["state"],"expired")

    def test_hardlinked_database_stops_all_access(self):
        import os
        os.link(self.path,self.path.with_suffix(".linked"))
        with self.assertRaises(RuntimeError):
            self.db.quota()

    def test_waiting_reader_wakes_on_the_finishing_commit(self):
        job = self.submit()
        _, ticket = self.reserve()
        self.db.accept(self.model, job, ticket)
        # With a 60 second slice only the commit notification can end the wait before join.
        self.db.WAIT_SLICE = 60
        entered = threading.Event()
        original = self.db._changed.wait

        def waiting(timeout=None):
            entered.set()
            return original(timeout)

        self.db._changed.wait = waiting
        result = {}
        reader = threading.Thread(target=lambda: result.update(self.db.get(job, 25)), daemon=True)
        reader.start()
        self.assertTrue(entered.wait(5))
        self.db.finish(self.model, job, ticket, "completed", "답변")
        reader.join(10)
        self.assertFalse(reader.is_alive())
        self.assertEqual((result["state"], result["output"]), ("completed", "답변"))
