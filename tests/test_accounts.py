"""Account ownership across SQLite restarts, the two HTTP listeners and stateless MCP.
All keys, requests, replies and project files in these tests are disposable."""
import concurrent.futures as cf
import http.client
import json
import os
from pathlib import Path
import host_support as support
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import host_os
from ledger import DEFAULT_ACCOUNT, LEASE, MAX_ACCOUNTS, MODELS, WINDOW, Ledger, Problem, digest
import server
from test_api import APIHarness
from workspace import Workspace, confinement


MODEL = MODELS[0]
POOL = (DEFAULT_ACCOUNT, "red", "blue")
ROOT = Path(__file__).resolve().parents[1]


class AccountLedgerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.path = self.home / "jobs.sqlite3"
        self.now = 200000
        self.db = self.open(create=True)
        if MODEL == "duetomation":
            self.db.set_plan_consent(True)
        self.task = {"model":MODEL, "prompt":"private task"}

    def open(self, accounts=POOL, **options):
        return Ledger(self.path, clock=lambda:self.now, accounts=accounts, **options)

    def reserve(self, account):
        offer = self.db.offer(MODEL, account=account)
        self.assertTrue(offer["available"], offer)
        self.assertNotIn("input", offer)
        return offer["id"], offer["ticket"]

    def test_concurrent_pull_binds_each_job_once_and_never_replays_a_received_task(self):
        first = self.db.submit("a", self.task)[0]
        second = self.db.submit("b", self.task)[0]
        self.assertNotIn("account", first)
        with cf.ThreadPoolExecutor(max_workers=2) as pool:
            offers = dict(zip(POOL[1:], pool.map(self.reserve, POOL[1:])))
        self.assertEqual({v[0] for v in offers.values()}, {first["id"], second["id"]})
        self.assertFalse(self.db.offer(MODEL)["available"])
        self.assertEqual(self.db.get(offers["red"][0])["account"], "red")
        self.db = self.open()
        job, old = offers["red"]
        self.now += 5
        renewed = self.db.offer(MODEL, account="red")
        self.assertEqual((renewed["id"], renewed["accept_by"]), (job, self.now - 5 + LEASE))
        with self.assertRaisesRegex(Problem, "wrong ticket"):
            self.db.accept(MODEL, job, old, account="red")
        self.now += LEASE
        self.assertEqual(self.db.get(job)["state"], "queued")
        self.assertFalse(self.db.offer(MODEL)["available"])  # expiry kept both original accounts
        self.assertEqual(self.reserve("blue")[0], offers["blue"][0])
        args = self.reserve("red")
        self.assertEqual(args[0], job)
        self.assertEqual(self.db.accept(MODEL, *args, account="red")["input"], self.task["prompt"])
        self.db = self.open()
        with self.assertRaisesRegex(Problem, "already dispatched"):
            self.db.accept(MODEL, *args, account="red")
        self.assertEqual(self.db.offer(MODEL, account="red")["reason"], "busy")
        self.assertFalse(self.db.finish(MODEL, *args, "completed", "red answer", account="red")["replay"])
        self.assertTrue(self.db.finish(MODEL, *args, "completed", "red answer", account="red")["replay"])
        with self.assertRaisesRegex(Problem, "wrong ticket"):
            self.db.finish(MODEL, *args, "completed", "red answer", account="blue")
        with self.db.tx(read_only=True) as db:
            self.assertIsNone(db.execute("SELECT prompt FROM jobs WHERE id=?", (job,)).fetchone()[0])

    def test_missing_account_keeps_requested_and_previously_reserved_destinations(self):
        first, _ = self.db.submit("pinned", {**self.task, "account":"red"})
        fresh, _ = self.db.submit("pull", self.task)
        self.assertEqual(first["account"], "red")
        self.assertEqual(self.reserve("blue")[0], fresh["id"])
        self.db = self.open(accounts=(DEFAULT_ACCOUNT,))
        self.now += LEASE
        self.assertFalse(self.db.offer(MODEL)["available"])
        self.assertEqual(self.db.get(fresh["id"])["account"], "blue")
        self.assertEqual(self.db.submit("pinned", {**self.task, "account":"red"}), (first, False))
        for data in (self.task, {**self.task, "account":DEFAULT_ACCOUNT}, {**self.task, "account":"blue"}):
            with self.assertRaisesRegex(Problem, "idempotency conflict"):
                self.db.submit("pinned", data)
        with self.assertRaisesRegex(Problem, "unknown account"):
            self.db.submit("new", {**self.task, "account":"red"})
        self.assertEqual(self.db.cancel(first["id"])["account"], "red")
        self.db = self.open()
        self.assertEqual(self.reserve("blue")[0], fresh["id"])
        self.assertFalse(self.db.offer(MODEL, account="red")["available"])

    def test_account_and_route_caps_recheck_at_accept_and_roll_off_together(self):
        self.db = self.open(caps={MODEL:2}, account_cap=1)
        for name in POOL:
            self.db.submit(name, {**self.task, "account":name, "ttl_seconds":86400})
        default, red, blue = [self.reserve(name) for name in POOL]
        self.db.accept(MODEL, *red, account="red")
        self.db.finish(MODEL, *red, "completed", "done", account="red")
        self.assertEqual(self.db.offer(MODEL, account="red")["reason"], "account_dispatch_cap")
        self.assertEqual(self.db.account_control("red", False)["paused"], "account_dispatch_cap")
        self.db.accept(MODEL, *blue, account="blue")
        self.db.finish(MODEL, *blue, "completed", "done", account="blue")
        self.assertEqual(self.db.control(MODEL, False)["paused"], "local_dispatch_cap")
        with self.assertRaisesRegex(Problem, "dispatch paused"):
            self.db.accept(MODEL, *default)
        accounts = {r["account"]:r for r in self.db.accounts_view()["data"]}
        self.assertEqual([accounts[a]["dispatches_5h"] for a in POOL], [0, 1, 1])
        self.now += WINDOW
        self.assertIsNone(self.db.quota()[MODEL]["paused"])
        new = self.reserve(DEFAULT_ACCOUNT)
        self.assertEqual(new[0], default[0])
        self.assertEqual(self.db.accept(MODEL, *new)["input"], self.task["prompt"])

    def test_original_v2_receipt_and_fingerprint_survive_migration_and_fence_downgrade(self):
        # Exercise the previous v2 reader/writer itself when the release commit is available locally.
        revision = "65a288d" if MODEL == "duetomation" else "e8c3db4"
        read = subprocess.run(["git", "-C", str(ROOT), "show", revision + ":ledger.py"], capture_output=True)
        if read.returncode:
            self.skipTest("previous release source unavailable")
        previous = {"__name__":"prior_release_ledger"}
        exec(compile(read.stdout, "prior_release_ledger.py", "exec"), previous)
        legacy_path = self.home / "legacy"
        if os.name == "nt":
            # The old schema and transactions are unchanged. Its POSIX file check needs the native ACL equivalent.
            previous["Ledger"]._check = Ledger._check
        old = previous["Ledger"](legacy_path, create=True, clock=lambda:self.now)
        if MODEL == "duetomation":
            old.set_plan_consent(True)
        old_job = old.submit("old", self.task)[0]["id"]
        old_offer = old.offer(MODEL)
        args = (MODEL, old_job, old_offer["ticket"])
        old.accept(*args)
        new = Ledger(legacy_path, clock=lambda:self.now)
        self.assertEqual(new.get(old_job)["account"], DEFAULT_ACCOUNT)
        self.assertEqual(new.submit("old", self.task)[0]["id"], old_job)
        new.finish(*args, "completed", "old receipt")
        self.assertTrue(old.finish(*args, "completed", "old receipt")["replay"])
        with new.tx(read_only=True) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 2)
        pooled = Ledger(legacy_path, clock=lambda:self.now, accounts=POOL)
        pooled.submit("private", {**self.task, "account":"red"})
        with self.assertRaisesRegex(RuntimeError, "Unrecognized job ledger"):
            old.offer(MODEL)
        self.assertFalse(pooled.offer(MODEL)["available"])
        with self.assertRaisesRegex(Problem, "idempotency conflict"):
            pooled.submit("old", {**self.task, "account":DEFAULT_ACCOUNT})

    def test_legacy_provider_stop_migrates_to_default_but_manual_route_hold_covers_the_pool(self):
        legacy = Ledger(self.home / "legacy-hold", create=True, clock=lambda:self.now)
        if MODEL == "duetomation":
            legacy.set_plan_consent(True)
        job, _ = legacy.submit("old", self.task)
        ticket = legacy.offer(MODEL)["ticket"]
        legacy.accept(MODEL, job["id"], ticket)
        legacy.finish(MODEL, job["id"], ticket, "login_required")
        self.assertEqual(legacy.accounts_view()["data"][0]["paused"], "login_required")
        legacy.account_control(DEFAULT_ACCOUNT, True)
        pool = Ledger(legacy.path, accounts=POOL, clock=lambda:self.now)
        self.assertEqual(pool.offer(MODEL)["reason"], "login_required")
        self.assertIsNone(pool.quota()[MODEL]["paused"])
        pool.control(MODEL, True)
        pool.account_control(DEFAULT_ACCOUNT, False)
        self.assertEqual(pool.offer(MODEL, account="red")["reason"], "manual")
        pool.control(MODEL, False)
        self.assertIsNone(pool.accounts_view()["data"][0]["paused"])
        self.assertEqual(pool.accounts_view()["data"][0]["dispatches_5h"], 1)

    def test_manual_route_and_worker_stops_survive_in_either_order_and_resume_separately(self):
        for first in ("manual", "worker"):
            for reason in ("login_required", "quota_exhausted", "uncertain"):
                with self.subTest(first=first, reason=reason):
                    path = self.home / (first + reason)
                    store = Ledger(path, create=True, clock=lambda:self.now)
                    if MODEL == "duetomation":
                        store.set_plan_consent(True)
                    job = store.submit("run", self.task)[0]["id"]
                    queued = store.submit("later", self.task)[0]["id"]
                    ticket = store.offer(MODEL)["ticket"]
                    store.accept(MODEL, job, ticket)
                    if first == "manual":
                        store.control(MODEL, True)
                    else:
                        store.finish(MODEL, job, ticket, reason)
                    with store.tx(read_only=True) as db:
                        self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 2)
                    if first == "manual":
                        store.finish(MODEL, job, ticket, reason)
                    else:
                        store.control(MODEL, True)
                    with store.tx(read_only=True) as db:
                        self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 3)
                    pooled = Ledger(path, accounts=POOL, clock=lambda:self.now)
                    self.assertEqual(pooled.offer(MODEL, account="red"), {"available":False, "reason":"manual"})
                    self.assertEqual(pooled.accounts_view()["data"][0]["paused"], reason)
                    if first == "manual":
                        pooled.control(MODEL, False)
                        self.assertEqual(pooled.offer(MODEL)["reason"], reason)
                        self.assertEqual(pooled.offer(MODEL, account="red")["id"], queued)
                        pooled.account_control(DEFAULT_ACCOUNT, False)
                    else:
                        pooled.account_control(DEFAULT_ACCOUNT, False)
                        self.assertEqual(pooled.offer(MODEL)["reason"], "manual")
                        pooled.control(MODEL, False)
                        self.assertEqual(pooled.offer(MODEL)["id"], queued)

    def test_recovery_route_hold_keeps_earlier_manual_pause_after_gadget_restart_or_consent_revocation(self):
        gadget = MODEL == "musemation"
        store = Ledger(self.home / "recovery", create=True, **({"gadget":True} if gadget else {}))
        if not gadget:
            store.set_plan_consent(True)
        job = store.submit("run", self.task)[0]["id"]
        transport = "gadget" if gadget else "connector"
        ticket = store.offer(MODEL, transport)["ticket"]
        store.accept(MODEL, job, ticket, transport)
        store.control(MODEL, True)
        if gadget:
            store.recover_gadget()
        else:
            store.set_plan_consent(False)
            store.set_plan_consent(True)
        self.assertEqual(store.quota()[MODEL]["paused"], "manual")
        pooled = Ledger(store.path, accounts=POOL)
        self.assertEqual(pooled.offer(MODEL, account="blue")["reason"], "manual")
        pooled.control(MODEL, False)
        self.assertIsNone(pooled.quota()[MODEL]["paused"])

    def test_pause_during_skill_read_fences_return_and_wrong_key_never_opens_the_file(self):
        self.db.submit("read", {**self.task, "account":"red"})
        args = self.reserve("red")
        self.db.accept(MODEL, *args, account="red")
        proof = dict(id=args[0], ticket=args[1], name="sample")
        class Profile:
            def read(profile, *ignored):
                self.db.account_control("red", True)
                return {"text":"private skill"}
        self.db.profile = Profile()
        with self.assertRaisesRegex(Problem, "wrong ticket"):
            self.db.read_skill(MODEL, proof, "blue")
        with self.assertRaisesRegex(Problem, "workspace paused"):
            self.db.read_skill(MODEL, proof, "red")
        self.assertFalse(self.db._may_run(args[0], digest(args[1])))
        self.assertEqual(self.db.finish(MODEL, *args, "quota_exhausted", account="red")["state"],
                         "quota_exhausted")
        self.assertEqual(self.db.offer(MODEL, account="red")["reason"], "quota_exhausted")

    def test_restart_with_a_single_worker_cannot_widen_a_pooled_command_grant(self):
        project = self.home / "writable"
        project.mkdir()
        with patch("workspace.confinement", return_value=True):
            workspace = Workspace(str(project), allow_write=True, allow_exec=True)
        self.addCleanup(workspace.close)
        self.db = self.open(workspace=workspace)
        job, _ = self.db.submit("before-restart", {**self.task, "account":DEFAULT_ACCOUNT, "workspace":"exec"})
        self.db = self.open(accounts=(DEFAULT_ACCOUNT,), workspace=workspace)
        uid, ticket = self.reserve(DEFAULT_ACCOUNT)
        self.assertEqual(uid, job["id"])
        with self.assertRaisesRegex(Problem, "workspace changed"):
            self.db.accept(MODEL, uid, ticket)
        self.db = self.open(workspace=workspace)
        received = self.db.accept(MODEL, uid, ticket)
        self.assertIn("shared project is read-only", received["instructions"])

    def test_finished_job_fences_new_writers_until_its_command_has_stopped(self):
        # Hold the command just before it returns, after the job is reported to the owner.
        from threading import Event
        project = self.home / "project"
        project.mkdir()
        with patch("workspace.confinement", return_value=True):
            self.db.workspace = Workspace(str(project), allow_write=True, allow_exec=True)
        self.addCleanup(self.db.workspace.close)
        self.db.submit("exec", {**self.task, "account":"red", "workspace":"exec"})
        self.db.submit("write", {**self.task, "account":"blue", "workspace":"write"})
        job, ticket = self.reserve("red")
        self.db.accept(MODEL, job, ticket, account="red")
        started, ended = Event(), Event()
        def running(*args):
            started.set()
            self.assertTrue(ended.wait(3))
            return dict(outcome="stopped", exit_code=None, output_bytes=0, output_sha256=None)
        with patch.object(self.db.workspace, "run", side_effect=running), cf.ThreadPoolExecutor(1) as executor:
            command = executor.submit(self.db.run_command, MODEL, {"id":job, "ticket":ticket, "command":"true"}, "red")
            try:
                self.assertTrue(started.wait(3))
                self.db.finish(MODEL, job, ticket, "failed", account="red")
                self.assertFalse(self.db.offer(MODEL, account="blue")["available"])
            finally:
                ended.set()
            self.assertEqual(command.result()["outcome"], "stopped")
        self.assertTrue(self.db.offer(MODEL, account="blue")["available"])

    @unittest.skipUnless(MODEL == "musemation", "Muse device transport")
    def test_gadget_only_accepts_default_and_never_reroutes_pinned_connector_jobs(self):
        job, _ = self.db.submit("connector", {**self.task, "account":"blue"})
        self.db = self.open(gadget=True)
        self.db.recover_gadget()
        self.assertEqual(self.db.worker_accounts(MODEL), (DEFAULT_ACCOUNT,))
        self.assertEqual([r["account"] for r in self.db.accounts_view()["data"]], [DEFAULT_ACCOUNT])
        with self.assertRaisesRegex(Problem, "unknown account"):
            self.db.submit("bad", {**self.task, "account":"blue"})
        with self.assertRaisesRegex(Problem, "unknown account"):
            self.db.offer(MODEL, "gadget", "blue")
        self.assertFalse(self.db.offer(MODEL, "gadget")["available"])
        self.assertEqual(self.db.get(job["id"])["account"], "blue")

    @unittest.skipUnless(MODEL == "duetomation", "Duet consent policy")
    def test_revocation_fences_all_named_workers_and_cancels_without_new_delivery(self):
        self.db.submit("running", {**self.task, "account":"red"})
        self.db.submit("offered", {**self.task, "account":"blue"})
        red, blue = self.reserve("red"), self.reserve("blue")
        self.db.accept(MODEL, *red, account="red")
        self.db.set_plan_consent(False)
        for call in (lambda:self.db.accept(MODEL, *blue, account="blue"),
                     lambda:self.db.finish(MODEL, *red, "failed", account="red"),
                     lambda:self.db.offer(MODEL, account="blue")):
            with self.assertRaisesRegex(Problem, "duet credit source unverified"):
                call()
        self.db.account_control("blue", False)
        self.db.control(MODEL, False)
        self.assertEqual(self.db.billing(), "blocked")
        for job in (red[0], blue[0]):
            self.assertEqual(self.db.get(job)["state"], "cancelled")


class AccountAPITests(APIHarness):
    account_ids = ("red", "blue")

    def submit_to(self, account, key, mode="none"):
        body = {**self.job, "role":"worker", "account":account, "workspace":mode}
        job = self.call("/v1/jobs", body, key=key, status=201)
        self.assertEqual(job["account"], account)
        return job

    def proof(self, account):
        offer = self.worker("reserve", {}, "account." + account)
        self.assertTrue(offer["available"], offer)
        return {k:offer[k] for k in ("id", "ticket")}

    def test_http_mcp_and_owner_credentials_are_bound_to_the_assigned_account(self):
        red, blue = "account.red", "account.blue"
        job = self.submit_to("red", "red-one")
        self.assertEqual(self.call("/v1/capabilities")["worker_accounts"], [DEFAULT_ACCOUNT, "blue", "red"])
        listing = self.call("/v1/accounts")
        self.assertEqual(listing["data"][-1], {"account":"red", "paused":None, "dispatches_5h":0, "cap_5h":None,
                                             "queued":1, "in_flight":0})
        for key in self.auth.values():
            self.assertNotIn(key, json.dumps(listing))
        self.call("/v1/accounts", who=red, status=401)
        self.call("/work/reserve", {}, "owner", remote=True, status=401)
        self.worker("reserve", {"account":"red"}, blue, status=400)
        self.assertFalse(self.worker("reserve", {}, blue)["available"])
        proof = self.proof("red")
        self.assertEqual(proof["id"], job["id"])
        wrong = self.rpc("tools/call", {"name":"receive", "arguments":proof}, blue)
        self.assertTrue(wrong["isError"])
        self.assertEqual(json.loads(wrong["content"][0]["text"])["error"]["code"], "stale_or_wrong_ticket")
        accepted = self.rpc("tools/call", {"name":"receive", "arguments":proof}, red)
        self.assertEqual(json.loads(accepted["content"][0]["text"])["input"], self.job["prompt"])
        self.worker("receive", proof, red, status=409)
        report = {**proof, "outcome":"completed", "output":"red only"}
        self.worker("report", report, blue, status=409)
        self.worker("report", report, red)
        self.assertTrue(self.worker("report", report, red)["replay"])
        self.assertEqual(self.call("/v1/jobs/" + job["id"])["output"], "red only")
        self.assertEqual(self.call("/v1/accounts")["data"][-1]["dispatches_5h"], 1)

    def test_2api_account_header_separates_replay_keys_in_both_text_apis(self):
        self.owner.product = True
        self.owner.keyless = True
        messages = {"model":MODEL, "messages":[{"role":"user", "content":"same question"}]}
        response = {"model":MODEL, "input":"same question", "background":True}
        for path, data, status in [("/v1/chat/completions", messages, 504), ("/v1/responses", response, 200)]:
            with self.subTest(path=path):
                self.call(path, data, hdr={"X-Worker-Account":"absent"}, status=404)
                self.call(path, data, hdr={"X-Worker-Account":"../red"}, status=400)
                ids = []
                for name in ("red", "blue", "red"):
                    conn = http.client.HTTPConnection("127.0.0.1", self.owner.server_port, timeout=5)
                    try:
                        conn.request("POST", path, json.dumps(data).encode(), {
                            "Content-Type":"application/json", "Authorization":"Bearer " + self.auth["owner"],
                            "X-Worker-Account":name})
                        reply = conn.getresponse()
                        body = reply.read()
                        self.assertEqual(reply.status, status, body)
                        ids.append(reply.getheader("X-Job-Id"))
                    finally:
                        conn.close()
                    self.assertEqual(self.db.get(ids[-1])["account"], name)
                self.assertEqual(ids[0], ids[2])
                self.assertNotEqual(ids[0], ids[1])
                self.assertEqual(self.proof("blue")["id"], ids[1])
                for uid in set(ids):
                    self.db.cancel(uid)

    def test_readiness_needs_contact_from_an_enabled_account(self):
        self.owner.product = True
        self.call("/v1/accounts/default/pause", {})
        self.worker("reserve", {}, "account.red")
        self.assertTrue(self.call("/v1/readiness")["ready"])
        self.call("/v1/accounts/red/pause", {})
        self.assertIsNone(self.call("/v1/accounts")["paused"])
        waiting = self.call("/v1/readiness", status=503)
        self.assertEqual((waiting["ready"], waiting["code"]), (False, "connector_requires_worker"))
        self.rpc("initialize", {"protocolVersion":"2025-06-18"}, "account.red")
        self.assertFalse(self.call("/v1/readiness", status=503)["ready"])

        self.rpc("initialize", {"protocolVersion":"2025-06-18"}, "account.blue")
        self.assertTrue(self.call("/v1/readiness")["ready"])
        self.assertEqual(self.worker("reserve", {}, "account.red")["reason"], "manual")
        self.assertTrue(self.call("/v1/readiness")["ready"])
        self.call("/v1/accounts/blue/pause", {})
        self.assertEqual(self.call("/v1/readiness", status=503)["code"], "manual")
        self.call("/v1/accounts/red/resume", {})
        self.assertTrue(self.call("/v1/readiness")["ready"])

    def test_completed_reply_from_capped_account_does_not_qualify_unseen_workers(self):
        self.owner.product = True
        self.db.account_cap = 1
        self.submit_to("red", "red-only")
        self.complete("account.red", "reply")
        waiting = self.call("/v1/readiness", status=503)
        self.assertTrue(waiting["provider_live_verified"])
        self.assertEqual(waiting["code"], "connector_requires_worker")
        self.assertIsNotNone(self.call("/v1/capabilities")["connection"]["worker_seen_at"])
        self.rpc("tools/call", {"name":"reserve", "arguments":{}}, "account.blue")
        self.assertTrue(self.call("/v1/readiness")["ready"])

    def test_provider_hold_and_manual_route_pause_are_independent(self):
        job = self.submit_to("red", "first")
        proof = self.proof("red")
        self.worker("receive", proof, "account.red")
        self.worker("report", {**proof, "outcome":"quota_exhausted"}, "account.red")
        self.assertEqual(self.call("/v1/accounts")["data"][-1]["paused"], "quota_exhausted")
        self.assertEqual(self.call("/v1/jobs/" + job["id"])["state"], "quota_exhausted")
        body = {**self.job, "role":"worker", "account":"red", "workspace":"none"}
        self.assertEqual(self.call("/v1/jobs", body, key="first")["id"], job["id"])
        self.assertEqual(self.call("/v1/jobs", body, key="second", status=429)["error"]["code"], "quota_exhausted")
        blue = self.submit_to("blue", "blue")
        self.call("/v1/quota/" + MODEL + "/pause", {})
        self.call("/v1/quota/" + MODEL + "/resume", {})
        self.assertEqual(self.worker("reserve", {}, "account.red")["reason"], "quota_exhausted")
        self.assertEqual(self.proof("blue")["id"], blue["id"])
        self.call("/v1/quota/" + MODEL + "/pause", {})
        self.call("/v1/accounts/red/resume", {})
        self.assertEqual(self.worker("reserve", {}, "account.red")["reason"], "manual")
        self.call("/v1/accounts/blue/pause", {})
        self.call("/v1/quota/" + MODEL + "/resume", {})
        self.assertEqual(self.worker("reserve", {}, "account.blue")["reason"], "manual")

    def test_a_refusal_and_the_account_list_say_whether_the_route_or_one_account_is_stopped(self):
        body = {**self.job, "role":"worker", "account":"red", "workspace":"none"}
        self.assertIsNone(self.call("/v1/accounts")["paused"])
        self.call("/v1/accounts/red/pause", {})
        self.assertIsNone(self.call("/v1/accounts")["paused"])  # the other accounts still take jobs
        own = self.call("/v1/jobs", body, key="one", status=409)["error"]
        self.assertEqual((own["code"], own["scope"]), ("manual", "account"))
        # The route's stop is named first, also while that account is stopped as well.
        self.call("/v1/quota/" + MODEL + "/pause", {})
        self.assertEqual(self.call("/v1/accounts")["paused"], "manual")
        whole = self.call("/v1/jobs", body, key="two", status=409)["error"]
        self.assertEqual((whole["code"], whole["scope"]), ("manual", "route"))
        unnamed = self.call("/v1/jobs", {k:v for k, v in body.items() if k != "account"}, key="three", status=409)
        self.assertEqual(unnamed["error"]["scope"], "route")
        # With every account stopped no job can be taken, which is a stop of the route as well.
        self.call("/v1/quota/" + MODEL + "/resume", {})
        for account in ("blue", DEFAULT_ACCOUNT):
            self.call("/v1/accounts/" + account + "/pause", {})
        self.assertEqual(self.call("/v1/accounts")["paused"], "manual")
        self.assertEqual(self.call("/v1/jobs", body, key="four", status=409)["error"]["scope"], "route")

    def test_project_writers_serialize_and_ticketed_files_belong_to_the_worker(self):
        project = self.home / "project"
        project.mkdir()
        (project / "note.txt").write_text("before", encoding="utf-8", newline="\n")
        self.db.workspace = Workspace(str(project), allow_write=True)
        self.addCleanup(self.db.workspace.close)
        self.submit_to("red", "write-red", "write")
        self.submit_to("blue", "write-blue", "write")
        red = self.proof("red")
        self.assertFalse(self.worker("reserve", {}, "account.blue")["available"])
        self.worker("receive", red, "account.red")
        self.assertFalse(self.worker("reserve", {}, "account.blue")["available"])
        change = {**red, "path":"note.txt", "old_text":"before", "new_text":"after"}
        self.assertEqual(self.worker("workspace_edit", change, "account.blue", status=409)["error"]["code"],
                         "stale_or_wrong_ticket")
        self.call("/v1/accounts/red/pause", {})
        self.assertEqual(self.worker("workspace_edit", change, "account.red", status=409)["error"]["code"],
                         "workspace_paused")
        self.assertEqual((project / "note.txt").read_text(encoding="utf-8"), "before")
        self.call("/v1/accounts/red/resume", {})
        self.worker("workspace_edit", change, "account.red")
        self.worker("report", {**red, "outcome":"completed", "output":"done"}, "account.red")
        blue = self.proof("blue")
        self.worker("receive", blue, "account.blue")
        self.assertEqual((project / "note.txt").read_text(encoding="utf-8"), "after")

    @unittest.skipUnless(confinement(), "requires macOS command confinement")
    def test_switching_exec_accounts_discards_private_home_and_temp_but_preserves_project(self):
        project = self.home / "project"
        project.mkdir()
        self.db.workspace = Workspace(str(project), allow_write=True, allow_exec=True)
        self.addCleanup(self.db.workspace.close)
        self.submit_to("red", "red-exec", "exec")
        self.submit_to("blue", "blue-exec", "exec")
        red = self.proof("red")
        task = self.worker("receive", red, "account.red")
        self.assertIn("shared project is read-only to shell commands", task["instructions"])
        self.assertFalse(self.call("/v1/capabilities")["exec"]["project_writes"])
        command = 'echo private > "$HOME/marker" && echo private > "$TMPDIR/marker"'
        self.worker("workspace_exec", {**red, "command":command}, "account.blue", status=409)
        result = self.worker("workspace_exec", {**red, "command":command}, "account.red")
        self.assertEqual(result["exit_code"], 0)
        denied = self.worker("workspace_exec", {**red, "command":"printf draft > note.txt"}, "account.red")
        self.assertNotEqual(denied["exit_code"], 0)
        self.assertFalse((project / "note.txt").exists())
        self.worker("workspace_write", {**red, "path":"note.txt", "content":"shared\n", "create":True}, "account.red")
        self.worker("report", {**red, "outcome":"completed", "output":"done"}, "account.red")
        blue = self.proof("blue")
        self.worker("receive", blue, "account.blue")
        inspect = 'test ! -e "$HOME/marker" && test ! -e "$TMPDIR/marker" && cat note.txt'
        result = self.worker("workspace_exec", {**blue, "command":inspect}, "account.blue")
        self.assertEqual((result["exit_code"], result["output"]), (0, "shared\n"))


class CommandScratchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.project = self.home / "Project"
        self.project.mkdir(mode=0o700)
        self.inner = self.project / "temp"
        self.inner.mkdir(mode=0o700)
        self.outside = self.home / "owner-temp"
        self.outside.mkdir(mode=0o700)
        (self.project / "notes.txt").write_text("project text\n", encoding="utf-8", newline="\n")

    def check_private_scratch(self, host_tmp):
        env = {"TMPDIR":str(host_tmp), "TEMP":str(self.outside), "TMP":str(self.outside)}
        with patch.dict(os.environ, env), patch("tempfile.tempdir", str(host_tmp)), \
                patch("workspace.confinement", return_value=True):
            workspace = Workspace(str(self.project), allow_write=True, allow_exec=True)
            self.addCleanup(workspace.close)
            scratch = Path(workspace._scratch_folder())
            self.assertTrue(scratch.parent.samefile(self.outside))
            support.assert_private(self, scratch)
            (scratch / "home" / "notes.txt").write_text("account draft\n", encoding="utf-8", newline="\n")
            (scratch / "tmp" / "draft.txt").write_text("account draft\n", encoding="utf-8", newline="\n")
            reader = Workspace(str(self.project))
            self.assertEqual([row["path"] for row in reader.call("workspace_list", {})["entries"]],
                             ["notes.txt", "temp"])
            self.assertEqual(reader.call("workspace_list", {"path":"temp"})["entries"], [])
            self.assertEqual(reader.call("workspace_search", {"query":"account draft"})["matches"], [])
            self.assertEqual(reader.call("workspace_read", {"path":"notes.txt"})["content"], "project text\n")
            workspace.close()
            self.assertFalse(scratch.exists())

    def test_project_and_nested_host_temp_do_not_contain_another_accounts_command_scratch(self):
        for target in (self.project, self.inner):
            with self.subTest(target=target.name):
                self.check_private_scratch(target)

    def test_case_alias_of_project_temp_is_the_same_directory(self):
        alias = self.home / "PROJECT" / "TEMP"
        if not alias.exists() or not alias.samefile(self.inner):
            self.skipTest("requires a case-insensitive filesystem")
        self.check_private_scratch(alias)

    def test_unavailable_external_temp_fails_before_creating_scratch(self):
        env = {"TMPDIR":str(self.inner), "TEMP":str(self.inner), "TMP":str(self.inner)}
        access = os.access
        def writable(path, mode):
            return Path(path).is_relative_to(self.project) and access(path, mode)
        with patch.dict(os.environ, env), patch("workspace.confinement", return_value=True), \
                patch("workspace.os.access", side_effect=writable):
            with self.assertRaisesRegex(ValueError, "exec_scratch_unavailable"):
                Workspace(str(self.project), allow_write=True, allow_exec=True)
        self.assertEqual(list(self.inner.iterdir()), [])


class AccountKeyTests(unittest.TestCase):
    def test_local_provisioning_is_private_idempotent_and_fences_missing_busy_account(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            env = {**host_os.environment(("OMATION_MEMORY_WRITER",)), MODEL.upper() + "_HOME":folder, "LC_ALL":"C.UTF-8"}
            def cli(*args):
                return subprocess.run([sys.executable, "-B", str(ROOT / "server.py"), *args],
                                      env=env, capture_output=True, timeout=5)
            self.assertEqual(cli("init").returncode, 0)
            first = cli("account-add", "team")
            self.assertEqual(first.returncode, 0, first.stderr)
            path = home / "account.team.key"
            support.assert_private(self, path)
            token = path.read_bytes()
            again = cli("account-add", "team")
            self.assertEqual(path.read_bytes(), token)
            self.assertEqual(again.returncode, 0, again.stderr)
            for value in server.keys(home).values():
                self.assertNotIn(value.encode(), first.stdout + first.stderr + again.stdout + again.stderr)
            for name in ("default", "", "../owner", "UPPER", "a" * 33):
                self.assertNotEqual(cli("account-add", name).returncode, 0)
            db = Ledger(home / "jobs.sqlite3", accounts=(DEFAULT_ACCOUNT, "team"))
            if MODEL == "duetomation":
                db.set_plan_consent(True)
            job, _ = db.submit("pinned", {"model":MODEL, "prompt":"private", "account":"team"})
            self.assertNotEqual(cli("account-remove", "team").returncode, 0)
            self.assertEqual(path.read_bytes(), token)
            saved = home / "previous-key"
            path.rename(saved)
            self.assertNotEqual(cli("account-add", "team").returncode, 0)
            self.assertFalse(path.exists())
            saved.rename(path)
            db.cancel(job["id"])
            self.assertEqual(cli("account-remove", "team").returncode, 0)
            self.assertFalse(path.exists())
            self.assertEqual(set(server.keys(home)), {"owner", MODEL})

    def test_missing_bootstrap_with_surviving_account_key_cannot_start_a_new_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            server.create_key(home / "account.survivor.key")
            env = {**host_os.environment(("OMATION_MEMORY_WRITER",)), MODEL.upper() + "_HOME":tmp}
            result = subprocess.run([sys.executable, "-B", str(ROOT / "server.py"), "init"], env=env,
                                    capture_output=True, timeout=5)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((home / "jobs.sqlite3").exists())
            self.assertFalse((home / "owner.key").exists())

    def test_unsafe_duplicate_keys_and_overfull_pools_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            seed = server.keys(home, True)
            name = home / "account.named.key"
            name.symlink_to(home / "owner.key")
            with self.assertRaises(SystemExit):
                server.keys(home)
            name.unlink()
            name.write_text(seed[MODEL], encoding="utf-8", newline="\n")
            name.chmod(0o600)
            with self.assertRaisesRegex(SystemExit, "repeated key"):
                server.keys(home)
            name.unlink()
            for i in range(MAX_ACCOUNTS):
                server.create_key(home / f"account.n{i}.key")
            with self.assertRaisesRegex(SystemExit, "too many accounts"):
                server.keys(home)
