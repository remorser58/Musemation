"""Chat completions as a stock OpenAI client sends them. Synthetic replies and loopback only."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import http.client
import json
import os
import signal
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import host_os
import chat
import ledger
from ledger import Ledger
import server
from server import Endpoint, keys

ROOT = Path(__file__).resolve().parents[1]
PATH = "/v1/chat/completions"
MODEL = "musemation"


def store(home):
    db = Ledger(home / "jobs.sqlite3", create=True)
    return db


class KeylessChat(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.auth = keys(self.home, True)
        self.db = store(self.home)
        self.srv = Endpoint(0, self.db, {"owner":self.auth["owner"]}, True, chat_wait=0, keyless=True)
        # A handler can still be recording a failure after the client reads the body.
        # Let server_close join it before the temporary ledger directory is removed.
        self.srv.daemon_threads = False
        self.srv.keepalive = .05
        threading.Thread(target=self.srv.serve_forever, args=(.01,), daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.addCleanup(self.db.halt)
        self.chat = {"model":MODEL, "messages":[{"role":"user", "content":"질문"}]}

    def open(self, body, **headers):
        conn = http.client.HTTPConnection("127.0.0.1", self.srv.server_port, timeout=10)
        self.addCleanup(conn.close)
        conn.request("POST", PATH, json.dumps(body).encode(),
                     {"Authorization":"Bearer " + self.auth["owner"],
                      "Content-Type":"application/json", **headers})
        return conn.getresponse()

    def post(self, body, status, **headers):
        response = self.open(body, **headers)
        raw = response.read()
        self.assertEqual(response.status, status, raw[:200])
        return response, json.loads(raw)

    def frames(self, raw):
        return [json.loads(line[6:]) for line in raw.decode().split("\n")
                if line.startswith("data: {")]

    def work(self, outcome="completed", output="answer"):
        """The connector's part: take the one queued job and report its outcome."""
        offer = self.db.offer(MODEL)
        self.assertTrue(offer["available"], offer)
        self.db.accept(MODEL, offer["id"], offer["ticket"])
        self.db.finish(MODEL, offer["id"], offer["ticket"], outcome,
                       output if outcome == "completed" else None)
        return offer["id"]

    def queued(self):
        return self.db.quota()[MODEL]["active"].get("queued", 0)

    def test_the_key_stays_required_without_the_flag(self):
        self.srv.keyless = False
        _, body = self.post(self.chat, 400)
        self.assertEqual(body["error"]["code"], "invalid_idempotency_key")
        self.assertEqual(self.queued(), 0)

    def test_same_request_joins_then_replays_then_starts_again(self):
        first, waiting = self.post(self.chat, 504)
        self.assertEqual(waiting["error"]["code"], "still_running")
        self.assertEqual((first.getheader("X-Should-Retry"), first.getheader("Retry-After")), ("true", "1"))
        job = first.getheader("X-Job-Id")
        self.assertEqual(self.post(self.chat, 504)[0].getheader("X-Job-Id"), job)
        self.assertEqual(self.work(), job)
        done, answer = self.post(self.chat, 200)
        self.assertEqual((done.getheader("X-Job-Id"), answer["choices"][0]["message"]["content"]),
                         (job, "answer"))
        # Neither an ignored control nor the order of fields in a message makes a new request.
        self.assertEqual(self.post({**self.chat, "temperature":1}, 200)[0].getheader("X-Job-Id"), job)
        swapped = {"model":MODEL, "messages":[{"content":"질문", "role":"user"}]}
        self.assertEqual(self.post(swapped, 200)[0].getheader("X-Job-Id"), job)
        # A request with a key keeps the bytes it was sent with.
        self.assertIn('{"content":"질문","role":"user"}', chat.parse(swapped)[0]["prompt"])
        self.assertIn('{"role":"user","content":"질문"}', chat.canonical(chat.parse(swapped)[0])["prompt"])
        self.assertEqual(self.queued(), 0)
        with patch.object(ledger, "REPLAY_SECONDS", 0):
            later = self.post(self.chat, 504)[0].getheader("X-Job-Id")
        self.assertNotEqual(later, job)
        keyed, pending = self.post(self.chat, 202, **{"Idempotency-Key":"mine"})
        self.assertNotIn(pending["id"], (job, later))
        self.assertEqual(keyed.getheader("X-Should-Retry"), "false")

    def test_a_failure_is_returned_once_before_a_new_job_starts(self):
        job = self.post(self.chat, 504)[0].getheader("X-Job-Id")
        self.work("failed")
        # A client that retries the 504 on its own gets the failure, not a second send.
        failed, body = self.post(self.chat, 502)
        self.assertEqual((failed.getheader("X-Job-Id"), failed.getheader("X-Should-Retry")), (job, "false"))
        self.assertEqual((body["error"]["code"], body["error"]["job_id"]), ("failed", job))
        # A second caller, a lost response or a client that retries the failure itself:
        # the failure is repeated from its first return, however long ago the job ended.
        with self.db.tx() as db:
            db.execute("UPDATE jobs SET ended_at=ended_at-3600 WHERE id=?", (job,))
        self.assertEqual(self.post(self.chat, 502)[0].getheader("X-Job-Id"), job)
        self.assertEqual(self.queued(), 0)
        # The client can receive the bytes before the handler commits told().
        deadline = time.monotonic() + 5
        while self.told_at() == [None] and time.monotonic() < deadline:
            time.sleep(.005)
        self.assertIsNotNone(self.told_at()[0], "The returned failure was not recorded")
        with patch.object(ledger, "FAILURE_SECONDS", 0):
            again = self.post(self.chat, 504)[0].getheader("X-Job-Id")
        self.assertNotEqual(again, job)
        self.assertEqual(self.queued(), 1)

    def test_a_key_is_forgotten_by_last_use_and_never_while_its_job_runs(self):
        request = {"model":MODEL, "prompt":"p"}

        def age():
            db = sqlite3.connect(self.db.path, isolation_level=None)
            try:
                db.execute("UPDATE auto_keys SET used_at=1")
            finally:
                db.close()

        def other(text):  # a different request, whose new key triggers the clean-up
            return self.db.auto_key({"model":MODEL, "prompt":text})

        key = self.db.auto_key(request)
        age()
        self.assertEqual(self.db.auto_key(request), key)  # a reuse counts as use
        other("b")
        job, _ = self.db.submit(key, request)
        age()
        other("c")
        self.assertEqual(self.db.auto_key(request), key)  # unfinished job keeps it
        self.assertEqual(self.work(), job["id"])
        age()
        other("d")
        self.assertNotEqual(self.db.auto_key(request), key)

    def test_concurrent_identical_requests_share_one_job(self):
        with ThreadPoolExecutor(8) as pool:
            jobs = set(pool.map(lambda _: self.post(self.chat, 504)[0].getheader("X-Job-Id"), range(16)))
        self.assertEqual(len(jobs), 1)
        self.assertEqual(self.queued(), 1)

    def test_a_stream_is_held_with_comments_until_the_answer(self):
        response = self.open({**self.chat, "stream":True, "stream_options":{"include_usage":True}})
        self.assertEqual((response.status, response.getheader("Content-Length")), (200, None))
        self.assertTrue(response.getheader("Content-Type").startswith("text/event-stream"))
        head = response.fp.readline()
        self.assertEqual(head, b": waiting\n")
        self.work()
        raw = head + response.read()
        frames = self.frames(raw)
        self.assertEqual([f["choices"][0]["delta"].get("content") for f in frames],
                         [None, "answer", None])
        self.assertEqual(frames[-1]["choices"][0]["finish_reason"], "stop")
        self.assertTrue(raw.endswith(b"data: [DONE]\n\n"))
        self.assertTrue(all("usage" not in f for f in frames))
        # No blank line follows a comment: some clients read one as an empty event.
        self.assertNotIn(b": waiting\n\n", raw)
        replay = self.open({**self.chat, "stream":True})
        self.assertEqual(replay.getheader("X-Job-Id"), response.getheader("X-Job-Id"))
        self.assertEqual(self.frames(replay.read()), frames)

    def test_a_stream_is_held_for_a_client_that_sent_its_own_key(self):
        self.srv.keyless = False  # a key was sent: the flag for keyless clients plays no part
        response = self.open({**self.chat, "stream":True}, **{"Idempotency-Key":"own-key-1"})
        self.assertEqual((response.status, response.getheader("Content-Length")), (200, None))
        self.assertTrue(response.getheader("Content-Type").startswith("text/event-stream"))
        self.assertEqual(response.fp.readline(), b": waiting\n")
        self.work()
        self.assertEqual([f["choices"][0]["delta"].get("content") for f in self.frames(response.read())],
                         [None, "answer", None])
        # A failure inside such a stream is an event too, and starts no window of a keyless request.
        other = {**self.chat, "messages":[{"role":"user", "content":"다른 질문"}], "stream":True}
        with patch.object(self.db, "told") as told:
            failed = self.open(other, **{"Idempotency-Key":"own-key-2"})
            self.assertEqual(failed.fp.readline(), b": waiting\n")
            job = self.work("failed")
            self.assertEqual(self.frames(failed.read())[-1]["error"]["job_id"], job)
        told.assert_not_called()
        # Without stream the client's own key still gets the job to poll while it is unfinished.
        third = {**self.chat, "messages":[{"role":"user", "content":"세 번째"}]}
        self.assertEqual(self.post(third, 202, **{"Idempotency-Key":"own-key-3"})[1]["state"], "queued")

    def test_a_held_stream_reports_the_failure_and_the_next_request_starts_again(self):
        response = self.open({**self.chat, "stream":True})
        self.assertEqual(response.fp.readline(), b": waiting\n")
        job = self.work("quota_exhausted")
        raw = response.read()
        error = self.frames(raw)[-1]["error"]
        self.assertEqual((error["code"], error["type"], error["job_id"]),
                         ("quota_exhausted", "rate_limit_error", job))
        self.assertNotIn(b"[DONE]", raw)
        # The stored failure is repeated first. After that the paused route refuses a new job.
        self.assertEqual(self.post(self.chat, 429)[1]["error"]["job_id"], job)
        with patch.object(ledger, "FAILURE_SECONDS", 0):
            refused, body = self.post(self.chat, 429)
        self.assertEqual((refused.getheader("X-Job-Id"), body["error"]["code"]), (None, "quota_exhausted"))
        self.assertEqual(self.queued(), 0)

    def test_the_failure_window_starts_when_a_held_stream_reports_it(self):
        now = [1_800_000_000]
        self.db.clock = lambda: now[0]
        response = self.open({**self.chat, "stream":True})
        self.assertEqual(response.fp.readline(), b": waiting\n")
        job = self.work("failed")
        self.assertEqual(self.frames(response.read())[-1]["error"]["job_id"], job)
        now[0] += ledger.FAILURE_SECONDS - 1
        self.assertEqual(self.post(self.chat, 502)[0].getheader("X-Job-Id"), job)
        now[0] += 1
        self.assertNotEqual(self.post(self.chat, 504)[0].getheader("X-Job-Id"), job)

    def test_only_a_returned_failure_starts_its_window_and_counts_as_use(self):
        now = [1_800_000_000]
        self.db.clock = lambda: now[0]
        request = {"model":MODEL, "prompt":"p"}
        key = self.db.auto_key(request)
        self.db.submit(key, request)
        self.work("failed")
        # Looking the key up is not a return: however long ago the job failed, the key is kept.
        self.assertEqual(self.db.auto_key(request), key)
        now[0] += ledger.FAILURE_SECONDS + 1
        self.assertEqual(self.db.auto_key(request), key)
        # The return counts as a use, so the clean-up run by an unrelated request keeps the key.
        raw = sqlite3.connect(self.db.path, isolation_level=None)
        try:
            raw.execute("UPDATE auto_keys SET used_at=1")
        finally:
            raw.close()
        self.db.told(key)
        self.db.auto_key({"model":MODEL, "prompt":"another request"})
        self.assertEqual(self.db.auto_key(request), key)
        now[0] += ledger.FAILURE_SECONDS
        self.assertNotEqual(self.db.auto_key(request), key)

    def test_a_failure_reply_that_could_not_be_written_starts_no_window(self):
        now = [1_800_000_000]
        self.db.clock = lambda: now[0]
        job = self.post(self.chat, 504)[0].getheader("X-Job-Id")
        self.work("failed")
        written = server.Handler.send

        def send(handler, status, value=None, extra=None):
            if status == 502:
                raise BrokenPipeError  # the client is gone before the stored failure is written
            return written(handler, status, value, extra)

        with patch.object(server.Handler, "send", send):
            with self.assertRaises(http.client.RemoteDisconnected):
                self.open(self.chat)
        now[0] += ledger.FAILURE_SECONDS + 1
        # That client never received the failure, so its retry gets it instead of a second job.
        failed, body = self.post(self.chat, 502)
        self.assertEqual((failed.getheader("X-Job-Id"), body["error"]["code"]), (job, "failed"))
        self.assertEqual(self.queued(), 0)

    def test_nothing_follows_the_failure_event_when_its_return_cannot_be_recorded(self):
        response = self.open({**self.chat, "stream":True})
        self.assertEqual(response.fp.readline(), b": waiting\n")
        with patch.object(self.db, "told", side_effect=sqlite3.OperationalError("database is locked")), \
                patch.object(self.srv, "handle_error") as reported:
            job = self.work("failed")
            frames = self.frames(response.read())
        self.assertEqual([f["error"]["code"] for f in frames], ["failed"])
        reported.assert_called_once()
        # The return was not recorded, so the failure is repeated, and recorded on that return.
        self.assertEqual(self.post(self.chat, 502)[0].getheader("X-Job-Id"), job)

    def test_a_return_is_timed_before_the_ledger_is_waited_for_and_the_earliest_is_kept(self):
        now = [1_800_000_000]
        self.db.clock = lambda: now[0]
        request = {"model":MODEL, "prompt":"p"}
        key = self.db.auto_key(request)
        self.db.submit(key, request)
        self.work("failed")
        opened = self.db.tx

        @contextmanager
        def slow(*args, **kwargs):
            now[0] += 3  # three seconds pass while the write lock is waited for
            with opened(*args, **kwargs) as db:
                yield db

        def stored():
            raw = sqlite3.connect(self.db.path, isolation_level=None)
            try:
                return tuple(raw.execute("SELECT told_at,used_at FROM auto_keys WHERE key=?", (key,)).fetchone())
            finally:
                raw.close()

        with patch.object(self.db, "tx", slow):
            self.db.told(key)
        self.assertEqual(stored(), (1_800_000_000, 1_800_000_000))
        now[0] = 1_800_000_000 - 10  # a handler that wrote earlier commits later
        self.db.told(key)
        self.assertEqual(stored(), (1_800_000_000 - 10, 1_800_000_000))

    def told_at(self):
        raw = sqlite3.connect(self.db.path, isolation_level=None)
        try:
            return [row[0] for row in raw.execute("SELECT told_at FROM auto_keys")]
        finally:
            raw.close()

    def test_a_stream_client_that_closed_before_the_failure_starts_no_window(self):
        now = [1_800_000_000]
        self.db.clock = lambda: now[0]
        self.srv.holds = threading.BoundedSemaphore(1)
        conn = http.client.HTTPConnection("127.0.0.1", self.srv.server_port, timeout=10)
        self.addCleanup(conn.close)
        conn.request("POST", PATH, json.dumps({**self.chat, "stream":True}).encode(),
                     {"Authorization":"Bearer " + self.auth["owner"], "Content-Type":"application/json"})
        response = conn.getresponse()
        self.assertEqual(response.fp.readline(), b": waiting\n")
        response.close()
        conn.close()  # the client gives up; the kernel still accepts one more write to it
        job = self.work("failed")
        self.assertTrue(self.srv.holds.acquire(timeout=10))  # the handler has finished
        self.srv.holds.release()
        self.assertEqual(self.told_at(), [None])
        now[0] += ledger.FAILURE_SECONDS + 1
        failed, body = self.post(self.chat, 502)
        self.assertEqual((failed.getheader("X-Job-Id"), body["error"]["code"]), (job, "failed"))
        self.assertEqual(self.queued(), 0)

    def test_a_client_that_closed_its_side_before_the_failure_reply_starts_no_window(self):
        now = [1_800_000_000]
        self.db.clock = lambda: now[0]
        self.srv.chat_wait = 10
        conn = http.client.HTTPConnection("127.0.0.1", self.srv.server_port, timeout=10)
        self.addCleanup(conn.close)
        conn.request("POST", PATH, json.dumps(self.chat).encode(),
                     {"Authorization":"Bearer " + self.auth["owner"], "Content-Type":"application/json"})
        for _ in range(500):
            if self.queued():
                break
            time.sleep(.01)
        # The client closes its sending side while the server waits. Unlike a full close this
        # never makes the write fail, so only the check before the write can tell.
        conn.sock.shutdown(socket.SHUT_WR)
        done, closing = threading.Event(), self.srv.shutdown_request

        def closed(request):
            closing(request)
            done.set()

        with patch.object(self.srv, "shutdown_request", closed):
            job = self.work("failed")
            self.assertTrue(done.wait(10))
        self.assertEqual(self.told_at(), [None])
        self.srv.chat_wait = 0
        now[0] += ledger.FAILURE_SECONDS + 1
        failed, body = self.post(self.chat, 502)
        self.assertEqual((failed.getheader("X-Job-Id"), body["error"]["code"]), (job, "failed"))
        self.assertEqual(self.queued(), 0)

    def test_a_stop_that_lands_after_the_check_is_not_slept_through(self):
        job, _ = self.db.submit("waiter", {"model":MODEL, "prompt":"p"})
        real, checks = self.db.stop.is_set, []

        def is_set():
            checks.append(None)
            if len(checks) == 1:
                self.db.halt()  # the stop arrives just after this check answered "not stopping"
                return False
            return real()

        with patch.object(self.db.stop, "is_set", is_set), \
                patch.object(self.db._changed, "wait", side_effect=AssertionError("slept through a stop")):
            self.assertEqual(self.db.get(job["id"], 30)["state"], "queued")

    def test_a_stopping_server_ends_held_streams_with_an_event(self):
        self.srv.keepalive = 60  # only the stop signal can end this wait in time
        response = self.open({**self.chat, "stream":True})
        self.assertEqual(response.fp.readline(), b": waiting\n")
        self.db.halt()
        error = self.frames(response.read())[-1]["error"]
        self.assertEqual((error["code"], error["job_id"]), ("still_running", response.getheader("X-Job-Id")))
        self.srv.drain(5)
        self.assertTrue(all(self.srv.holds.acquire(blocking=False) for _ in range(self.srv.held)))

    def test_without_a_free_hold_the_stream_request_is_answered_at_once(self):
        self.srv.holds = threading.BoundedSemaphore(1)
        self.srv.holds.acquire()
        response, body = self.post({**self.chat, "stream":True}, 504)
        self.assertEqual((response.getheader("Content-Type"), body["error"]["code"]),
                         ("application/json", "still_running"))
        # A stream client that sent its own key is told the same, not handed a job to poll.
        keyed, body = self.post({**self.chat, "stream":True}, 504, **{"Idempotency-Key":"own-key"})
        self.assertEqual((keyed.getheader("X-Should-Retry"), body["error"]["code"]), ("true", "still_running"))

    def test_without_a_free_hold_an_answer_inside_the_wait_is_still_a_stream(self):
        class Taken(threading.BoundedSemaphore):
            """Every hold is taken. Tells when a request has asked for one."""

            def __init__(self):
                super().__init__(1)
                super().acquire()
                self.asked = threading.Event()

            def acquire(self, blocking=True, timeout=None):
                got = super().acquire(blocking, timeout)
                self.asked.set()
                return got

        self.srv.holds, self.srv.chat_wait = Taken(), 10
        conn = http.client.HTTPConnection("127.0.0.1", self.srv.server_port, timeout=15)
        self.addCleanup(conn.close)
        conn.request("POST", PATH, json.dumps({**self.chat, "stream":True}).encode(),
                     {"Authorization":"Bearer " + self.auth["owner"], "Content-Type":"application/json"})
        # The request was refused a hold while its job was unfinished. Only then does the job end.
        self.assertTrue(self.srv.holds.asked.wait(10))
        self.work()
        response = conn.getresponse()
        raw = response.read()
        self.assertEqual(response.status, 200, raw[:200])
        self.assertTrue(response.getheader("Content-Type").startswith("text/event-stream"))
        self.assertIsNotNone(response.getheader("Content-Length"))  # sent whole, not held open
        self.assertEqual([f["choices"][0]["delta"].get("content") for f in self.frames(raw)],
                         [None, "answer", None])
        self.assertTrue(raw.endswith(b"data: [DONE]\n\n"))

    def test_a_dropped_stream_frees_its_hold_and_keeps_the_answer(self):
        self.srv.holds = threading.BoundedSemaphore(1)
        response = self.open({**self.chat, "stream":True})
        self.assertEqual(response.fp.readline(), b": waiting\n")
        job = response.getheader("X-Job-Id")
        response.close()
        self.work()
        self.assertTrue(self.srv.holds.acquire(timeout=10))
        self.srv.holds.release()
        done, answer = self.post(self.chat, 200)
        self.assertEqual((done.getheader("X-Job-Id"), answer["choices"][0]["message"]["content"]),
                         (job, "answer"))

    def test_a_ledger_from_an_earlier_release_gains_the_table(self):
        raw = sqlite3.connect(self.db.path, isolation_level=None)
        try:
            raw.execute("DROP TABLE auto_keys")
        finally:
            raw.close()
        self.srv.store = self.db = Ledger(self.db.path)
        job = self.post(self.chat, 504)[0].getheader("X-Job-Id")
        self.assertEqual(self.work(), job)
        self.assertEqual(self.post(self.chat, 200)[0].getheader("X-Job-Id"), job)

    def test_capabilities_describe_the_chat_contract(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.srv.server_port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("GET", "/v1/capabilities", headers={"Authorization":"Bearer " + self.auth["owner"]})
        info = json.loads(conn.getresponse().read())
        self.assertEqual(info["keyless_chat"]["enabled"], True)
        self.assertEqual((info["keyless_chat"]["replay_seconds"], info["keyless_chat"]["failure_seconds"]),
                         (ledger.REPLAY_SECONDS, ledger.FAILURE_SECONDS))
        self.srv.keyless = False
        conn.request("GET", "/v1/capabilities", headers={"Authorization":"Bearer " + self.auth["owner"]})
        self.assertEqual(json.loads(conn.getresponse().read())["keyless_chat"]["enabled"], False)


class ServedFlag(unittest.TestCase):
    def test_serve_flag_holds_a_keyless_stream_and_ends_it_on_stop(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = Path(temp.name).resolve()
        token = keys(home, True)["owner"]
        store(home)
        # Both sockets stay bound until both numbers are known, so the two ports differ.
        with socket.socket() as first, socket.socket() as second:
            first.bind(("127.0.0.1", 0))
            second.bind(("127.0.0.1", 0))
            ports = [str(first.getsockname()[1]), str(second.getsockname()[1])]
        env = {**host_os.environment(("OMATION_MEMORY_WRITER",)), "HOME":str(home), "MUSEMATION_HOME":str(home), "LC_ALL":"C.UTF-8"}
        proc = subprocess.Popen([sys.executable, "-B", str(ROOT / "server.py"), "serve", "--keyless-chat",
                                 "--port", ports[0], "--worker-port", ports[1]],
                                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0)
        try:
            self.assertIn(ports[0].encode(), proc.stdout.readline())
            conn = http.client.HTTPConnection("127.0.0.1", int(ports[0]), timeout=10)
            self.addCleanup(conn.close)
            body = {"model":MODEL, "stream":True, "messages":[{"role":"user", "content":"x"}]}
            conn.request("POST", PATH, json.dumps(body).encode(),
                         {"Authorization":"Bearer " + token, "Content-Type":"application/json"})
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.fp.readline(), b": waiting\n")
            proc.send_signal(signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGTERM)
            last = response.read().decode().strip().split("\n")[-1]
            self.assertEqual(json.loads(last[6:])["error"]["code"], "still_running")
        finally:
            if proc.poll() is None and sys.exc_info()[0] is not None:
                proc.terminate()
            _, err = proc.communicate(timeout=10)
            proc.stdout.close()
            proc.stderr.close()
        self.assertEqual((proc.returncode, err), (0, b""))


if __name__ == "__main__":
    unittest.main()
