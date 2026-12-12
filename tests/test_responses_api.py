"""Responses wire contract and durable lifecycle, using only temporary local jobs."""
import concurrent.futures as cf
import http.client
import json
from pathlib import Path
import secrets
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

from ledger import FINAL, MODELS, PROMPT_BYTES, Ledger, Problem
import responses_api as api
from server import Endpoint


def explain(status, code, **extra):
    return {"error":{"code":code, "message":api.HINTS.get(code, code), **extra}}


def failed(job):
    if job["state"] not in FINAL:
        return 504, explain(504, "still_running", job_id=job["id"])
    status = 429 if job["state"] == "quota_exhausted" else 409 if job["state"] == "cancelled" else 502
    return status, explain(status, job["state"], job_id=job["id"])


def events(raw):
    found = []
    for block in raw.decode("utf-8").strip().split("\n\n"):
        lines = block.splitlines()
        kind = next(line[7:] for line in lines if line.startswith("event: "))
        data = json.loads(next(line[6:] for line in lines if line.startswith("data: ")))
        if data["type"] != kind:
            raise AssertionError("event name and data type differ")
        found.append(data)
    return found


class Handler:
    def __init__(self, db, *, path="/v1/responses", method="POST", key="request-1", keyless=False):
        self.path, self.command, self.key = path, method, key
        self.server = SimpleNamespace(store=db, keyless=keyless, chat_wait=0)
        self.sent = []
        self.closed = False
        self.send_error = False
        self.hold_call = None
        self.on_hold = None

    def header(self, name, default=""):
        return self.key if name == "Idempotency-Key" and self.key is not None else default

    def send(self, status, body=None, extra=None):
        if self.send_error:
            raise OSError("synthetic closed output")
        self.sent.append((status, body, extra or {}))

    def gone(self):
        return self.closed

    def hold(self, key, job, headers, **callbacks):
        self.hold_call = (key, job, headers, callbacks)
        return self.on_hold(key, job, headers, callbacks) if self.on_hold else False


class ResponsesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "jobs.sqlite3"
        self.now = 100000
        self.model = MODELS[0]
        self.db = self.open(create=True)
        if hasattr(self.db, "set_plan_consent"):
            self.db.set_plan_consent(True)
        self.request = {"model":self.model, "input":"질문입니다."}

    def open(self, **kw):
        return Ledger(self.path, clock=lambda:self.now, **kw)

    def call(self, data=None, **kw):
        handler = Handler(self.db, **kw)
        handled = api.route(handler, self.request if data is None and handler.command == "POST" else data,
                            failure=failed, error_body=explain)
        self.assertTrue(handled)
        return handler

    def count(self):
        with self.db.tx(read_only=True) as conn:
            return conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]

    def receive(self):
        offer = self.db.offer(self.model)
        self.assertTrue(offer["available"])
        self.db.accept(self.model, offer["id"], offer["ticket"])
        return offer

    def finish(self, outcome="completed", output="검증된 합성 답변"):
        offer = self.receive()
        self.db.finish(self.model, offer["id"], offer["ticket"], outcome,
                       output if outcome == "completed" else None)
        return offer["id"]

    def test_string_and_text_content_spellings_have_one_canonical_transcript(self):
        base = api.parse(self.request)
        for part in ({"content":"질문입니다.", "role":"user"},
                     {"type":"message", "role":"user", "content":[{"text":"질문입니다.", "type":"input_text"}]}):
            self.assertEqual(api.parse({**self.request, "input":[part]}), base)

    def test_full_history_keeps_roles_instructions_and_assistant_phase(self):
        history = [{"role":"system", "content":"Keep the source language."},
                   {"role":"user", "content":[{"type":"input_text", "text":"첫 질문"}]},
                   {"id":"msg_previous", "type":"message", "role":"assistant", "status":"completed",
                    "phase":"final_answer", "content":[{"type":"output_text", "text":"첫 답변",
                                                           "annotations":[], "logprobs":[]}]},
                   {"role":"user", "content":"후속 질문"}]
        request, stream, settings = api.parse({**self.request, "input":history, "instructions":"Be precise."})
        turns = json.loads(request["prompt"][len(api.INTRO):])
        self.assertEqual([t["role"] for t in turns], ["developer", "system", "user", "assistant", "user"])
        self.assertEqual(turns[3], {"role":"assistant", "content":"첫 답변", "phase":"final_answer"})
        self.assertEqual(turns[-1]["content"], "후속 질문")
        self.assertFalse(stream)
        self.assertEqual(settings["instructions"], "Be precise.")

    def test_unsupported_modes_are_rejected_before_any_job_exists(self):
        cases = [
            {"store":False}, {"store":None}, {"previous_response_id":"resp_previous"},
            {"conversation":"conv_previous"}, {"tools":[{"type":"function", "name":"run"}]},
            {"tool_choice":"required"}, {"parallel_tool_calls":True},
            {"text":{"format":{"type":"json_schema", "schema":{}}}}, {"text":{"verbosity":"low"}},
            {"include":["reasoning.encrypted_content"]}, {"truncation":"auto"}, {"temperature":0.7},
            {"background":1}, {"stream":"true"}, {"input":[{"type":"function_call_output", "output":"x"}]},
            {"input":[{"type":"reasoning", "summary":[]}]},
            {"input":[{"role":"user", "content":[{"type":"input_image", "image_url":"https://example.com/x"}]}]},
            {"input":[{"role":"user", "content":[{"type":"input_file", "file_id":"file_x"}]}]},
            {"input":[{"role":"assistant", "content":"An unfinished conversation."}]},
            {"input":[{"role":"user", "content":"question", "unrecognized":True}]},
        ]
        for modification in cases:
            with self.subTest(modification=modification), self.assertRaises(Problem):
                self.call({**self.request, **modification})
            self.assertEqual(self.count(), 0)

    def test_context_cap_counts_utf8_history_and_instructions(self):
        for modification in ({"input":"한" * (PROMPT_BYTES // 3)},
                             {"input":"a" * (PROMPT_BYTES - 100), "instructions":"b" * 200}):
            with self.subTest(modification=list(modification)), self.assertRaises(Problem) as caught:
                self.call({**self.request, **modification})
            self.assertEqual(caught.exception.code, "context_length_exceeded")
        self.assertEqual(self.count(), 0)

    def test_invalid_metadata_and_surrogates_never_create_a_job(self):
        for metadata in (["x"], {str(i):"v" for i in range(17)}, {"k" * 65:"v"},
                         {"k":"v" * 513}, {"k":1}, {"k":"\ud800"}, {"k":"bad\0value"}):
            with self.subTest(metadata=repr(metadata)), self.assertRaises(Problem) as caught:
                self.call({**self.request, "metadata":metadata})
            self.assertEqual(caught.exception.code, "invalid_response_metadata")
        self.assertEqual(self.count(), 0)

    def test_background_returns_a_stored_response_and_preserves_ledger_version(self):
        handler = self.call({**self.request, "background":True, "instructions":"짧게 답하세요.",
                             "metadata":{"purpose":"offline fixture"}})
        status, response, headers = handler.sent[0]
        self.assertEqual((status, response["object"], response["status"]), (200, "response", "queued"))
        self.assertTrue(response["background"])
        self.assertTrue(response["store"])
        self.assertEqual(response["instructions"], "짧게 답하세요.")
        self.assertEqual(response["metadata"], {"purpose":"offline fixture"})
        self.assertEqual(response["output"], [])
        self.assertIsNone(response["usage"])
        self.assertEqual(headers["Location"], "/v1/responses/" + response["id"])
        with self.db.tx(read_only=True) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 2)

    def test_get_does_not_claim_a_job_created_through_another_api(self):
        job, _ = self.db.submit("plain", {"model":self.model, "prompt":"not a Responses request"})
        for path, method, data in (("/v1/responses/resp_" + job["id"], "GET", None),
                                   ("/v1/responses/resp_" + job["id"] + "/cancel", "POST", {})):
            with self.subTest(path=path), self.assertRaises(Problem) as caught:
                self.call(data, path=path, method=method)
            self.assertEqual((caught.exception.status, caught.exception.code), (404, "response_not_found"))
        self.assertEqual(self.db.get(job["id"])["state"], "queued")

    def test_record_result_and_metadata_survive_restart(self):
        created = self.call({**self.request, "background":True, "instructions":"Use Korean.", "metadata":{"x":"y"}})
        path = created.sent[0][2]["Location"]
        offer = self.receive()
        self.db = self.open()
        self.db.finish(self.model, offer["id"], offer["ticket"], "completed", "완료")
        result = self.call(path=path, method="GET").sent[0][1]
        self.assertEqual((result["status"], result["instructions"], result["metadata"]),
                         ("completed", "Use Korean.", {"x":"y"}))
        self.assertEqual(result["output"][0]["content"][0]["text"], "완료")
        self.assertIsNone(result["usage"])
        self.assertEqual(result["completed_at"], self.now)

    def test_cancel_is_idempotent_and_only_for_background_responses(self):
        response = self.call({**self.request, "background":True}).sent[0]
        path = response[2]["Location"] + "/cancel"
        first = self.call({}, path=path).sent[0][1]
        second = self.call({}, path=path).sent[0][1]
        self.assertEqual(first, second)
        self.assertEqual(first["status"], "cancelled")
        self.assertIsNone(first["completed_at"])
        sync = self.call(key="sync").sent[0]
        with self.assertRaises(Problem) as caught:
            self.call({}, path=sync[2]["Location"] + "/cancel")
        self.assertEqual(caught.exception.code, "response_not_background")
        self.assertEqual(self.db.get(sync[2]["X-Job-Id"])["state"], "queued")

    def test_cancelling_a_received_background_job_keeps_the_uncertain_dispatch_hold(self):
        path = self.call({**self.request, "background":True}).sent[0][2]["Location"]
        offer = self.receive()
        self.assertEqual(self.call({}, path=path + "/cancel").sent[0][1]["status"], "cancelled")
        self.assertEqual(self.db.offer(self.model)["reason"], "uncertain")
        with self.assertRaises(Problem):
            self.db.finish(self.model, offer["id"], offer["ticket"], "completed", "late")

    def test_changed_metadata_cannot_overwrite_a_keyed_response(self):
        original = {**self.request, "background":True, "metadata":{"tag":"original"}}
        location = self.call(original).sent[0][2]["Location"]
        for changed in ({**original, "metadata":{"tag":"changed"}}, {**original, "background":False}):
            with self.assertRaises(Problem) as caught:
                self.call(changed)
            self.assertEqual(caught.exception.code, "response_metadata_conflict")
        self.assertEqual(self.count(), 1)
        self.assertEqual(self.call(path=location, method="GET").sent[0][1]["metadata"], {"tag":"original"})

    def test_keyless_equivalent_inputs_share_one_job_but_changed_metadata_does_not(self):
        first = self.call({**self.request, "background":True}, key=None, keyless=True).sent[0][1]
        second = self.call({"input":[{"content":[{"text":"질문입니다.", "type":"input_text"}], "role":"user"}],
                            "background":True, "model":self.model}, key=None, keyless=True).sent[0][1]
        self.assertEqual(first["id"], second["id"])
        third = self.call({**self.request, "background":True, "metadata":{"new":"request"}},
                          key=None, keyless=True).sent[0][1]
        self.assertNotEqual(first["id"], third["id"])
        self.assertEqual(self.count(), 2)

    def test_a_submit_before_a_crash_is_bound_on_retry_without_redispatch(self):
        body = {**self.request, "background":True}
        request, _, _ = api.parse(body)
        job, _ = self.db.submit("request-1", request)
        self.db = self.open()
        replay = self.call(body).sent[0][1]
        self.assertEqual(replay["id"], "resp_" + job["id"])
        self.assertEqual(self.count(), 1)

    def test_failure_readback_starts_the_keyless_retry_window(self):
        body = {**self.request, "background":True}
        first = self.call(body, key=None, keyless=True).sent[0]
        self.finish("failed")
        self.now += 500
        self.assertEqual(self.call(path=first[2]["Location"], method="GET").sent[0][1]["status"], "failed")
        self.now += 59
        self.assertEqual(self.call(body, key=None, keyless=True).sent[0][1]["id"], first[1]["id"])
        self.now += 2
        self.assertNotEqual(self.call(body, key=None, keyless=True).sent[0][1]["id"], first[1]["id"])
        self.assertEqual(self.count(), 2)

    def test_closed_or_failed_readback_does_not_start_the_failure_window(self):
        body = {**self.request, "background":True}
        first = self.call(body, key=None, keyless=True).sent[0]
        self.finish("failed")
        for closed, send_error in ((True, False), (False, True)):
            handler = Handler(self.db, path=first[2]["Location"], method="GET")
            handler.closed, handler.send_error = closed, send_error
            if send_error:
                with self.assertRaises(OSError):
                    api.route(handler, None, failure=failed, error_body=explain)
            else:
                api.route(handler, None, failure=failed, error_body=explain)
            with self.db.tx(read_only=True) as conn:
                self.assertIsNone(conn.execute("SELECT told_at FROM auto_keys").fetchone()[0])
        self.now += 1000
        replay = self.call(body, key=None, keyless=True).sent[0][1]
        self.assertEqual(replay["id"], first[1]["id"])
        self.assertEqual(self.count(), 1)

    def test_sync_wait_timeout_has_a_response_location_and_safe_retry(self):
        first = self.call().sent[0]
        self.assertEqual(first[0], 504)
        self.assertEqual(first[1]["error"]["code"], "still_running")
        self.assertEqual(first[2]["X-Should-Retry"], "true")
        self.finish()
        completed = self.call().sent[0]
        self.assertEqual(completed[0], 200)
        self.assertEqual(completed[1]["status"], "completed")
        self.assertEqual(completed[2]["Location"], first[2]["Location"])
        self.assertEqual(self.count(), 1)

    def test_stream_replay_has_typed_sequenced_events_and_no_made_up_usage(self):
        self.call()
        self.finish(output="한글\nsecond line")
        result = self.call({**self.request, "stream":True}).sent[0]
        self.assertEqual(result[0], 200)
        parsed = events(result[1])
        self.assertEqual([event["sequence_number"] for event in parsed], list(range(9)))
        self.assertEqual(parsed[0]["type"], "response.created")
        self.assertEqual(parsed[4]["type"], "response.output_text.delta")
        self.assertEqual(parsed[4]["delta"], "한글\nsecond line")
        self.assertEqual(parsed[-1]["type"], "response.completed")
        final = parsed[-1]["response"]
        self.assertEqual(final, self.call(path=result[2]["Location"], method="GET").sent[0][1])
        self.assertIsNone(final["usage"])
        self.assertNotIn(b"[DONE]", result[1])
        self.assertEqual(self.count(), 1)

    def test_hold_callbacks_keep_response_metadata_after_the_ledger_refreshes_the_job(self):
        handler = Handler(self.db)
        def hold(key, job, headers, callbacks):
            self.finish()
            refreshed = self.db.get(job["id"])
            handler.send(200, callbacks["completion"](refreshed, True), headers)
            self.assertIs(callbacks["stream_error"], api.stream_error)
            return True
        handler.on_hold = hold
        self.assertTrue(api.route(handler, {**self.request, "stream":True, "metadata":{"origin":"held"}},
                                  failure=failed, error_body=explain))
        self.assertEqual(events(handler.sent[0][1])[-1]["response"]["metadata"], {"origin":"held"})

    def test_no_free_hold_returns_504_to_every_stream_client_without_a_new_job(self):
        for key in ("explicit", None):
            body = {**self.request, "stream":True}
            first = self.call(body, key=key, keyless=True)
            replay = self.call(body, key=key, keyless=True)
            self.assertIsNotNone(first.hold_call)
            self.assertEqual(first.sent[0][0], 504)
            self.assertEqual(first.sent[0][2]["X-Should-Retry"], "true")
            self.assertEqual(first.sent[0][2]["X-Response-Id"], replay.sent[0][2]["X-Response-Id"])
        self.assertEqual(self.count(), 2)

    def test_stream_error_uses_the_responses_error_event(self):
        parsed = events(api.stream_error(explain(502, "failed")))
        self.assertEqual(parsed, [{"type":"error", "code":"failed", "message":"failed", "param":None,
                                   "sequence_number":0}])

    def test_response_routes_do_not_consume_old_endpoints_and_reject_query_resume(self):
        for path in ("/v1/jobs", "/v1/chat/completions", "/v1/responses-other"):
            self.assertFalse(api.route(Handler(self.db, path=path), {}, failure=failed, error_body=explain))
        location = self.call({**self.request, "background":True}).sent[0][2]["Location"]
        with self.assertRaises(Problem) as caught:
            self.call(path=location + "?stream=true&starting_after=4", method="GET")
        self.assertEqual(caught.exception.code, "responses_query_unsupported")
        wrong = self.call({}, path=location).sent[0]
        self.assertEqual((wrong[0], wrong[2]["Allow"]), (405, "GET"))

    if hasattr(Ledger, "set_plan_consent"):
        def test_existing_provider_billing_gate_is_not_changed_by_responses(self):
            self.db.set_plan_consent(False)
            with self.assertRaises(Problem) as caught:
                self.call({**self.request, "background":True})
            self.assertEqual(caught.exception.code, "duet_credit_source_unverified")
            self.assertEqual(self.count(), 0)


class ResponsesHTTPTests(unittest.TestCase):
    """Exercise authenticated product routes and real local worker delivery."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.model = MODELS[0]
        self.alias = "duet2api" if self.model == "duetomation" else "muse2api"
        self.db = Ledger(Path(temporary.name) / "jobs.sqlite3", create=True)
        if hasattr(self.db, "set_plan_consent"):
            self.db.set_plan_consent(True)
        self.owner_key, self.worker_key = secrets.token_hex(32), secrets.token_hex(32)
        self.owner = Endpoint(0, self.db, {"owner":self.owner_key}, True,
                              chat_wait=0, keyless=True, product=True)
        self.worker = Endpoint(0, self.db, {self.model:self.worker_key}, False)
        services = (self.owner, self.worker)
        threads = []
        for service in services:
            thread = threading.Thread(target=service.serve_forever, args=(.02,), daemon=True)
            thread.start()
            threads.append(thread)

        def stop():
            self.db.halt()
            for service in services:
                service.shutdown()
                service.server_close()
            for thread in threads:
                thread.join(2)
        self.addCleanup(stop)
        self.body = {"model":self.alias, "input":"실제 HTTP 경로의 합성 질문"}

    def request(self, path, data=None, *, method=None, key=None, status=200,
                token=None, remote=False, headers=None):
        service = self.worker if remote else self.owner
        default_token = self.worker_key if remote else self.owner_key
        outgoing = {"Authorization":"Bearer " + (default_token if token is None else token)}
        body = data if isinstance(data, bytes) else None if data is None else json.dumps(data).encode()
        if body is not None:
            outgoing["Content-Type"] = "application/json"
        if key is not None:
            outgoing["Idempotency-Key"] = key
        outgoing.update(headers or {})
        conn = http.client.HTTPConnection("127.0.0.1", service.server_port, timeout=5)
        try:
            conn.request(method or ("GET" if data is None else "POST"), path, body, outgoing)
            response = conn.getresponse()
            raw = response.read()
            self.assertEqual(response.status, status, raw[:300])
            result = raw if response.getheader("Content-Type", "").startswith("text/event-stream") else json.loads(raw)
            return result, dict(response.getheaders())
        finally:
            conn.close()

    def finish(self, output="워커가 확정한 합성 답변", outcome="completed"):
        offer, _ = self.request("/work/reserve", {}, remote=True)
        self.assertTrue(offer["available"])
        proof = {name:offer[name] for name in ("id", "ticket")}
        received, _ = self.request("/work/receive", proof, remote=True)
        report = {**proof, "outcome":outcome}
        if outcome == "completed":
            report["output"] = output
        self.request("/work/report", report, remote=True)
        return offer["id"], received

    def open_stream(self, body):
        conn = http.client.HTTPConnection("127.0.0.1", self.owner.server_port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("POST", "/v1/responses", json.dumps(body).encode(), {
            "Authorization":"Bearer " + self.owner_key, "Content-Type":"application/json"})
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        self.assertTrue(response.getheader("Content-Type").startswith("text/event-stream"))
        self.assertEqual(response.readline(), b": waiting\n")
        return response

    def count(self):
        with self.db.tx(read_only=True) as conn:
            return conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]

    def test_product_models_owner_keys_and_worker_listener_are_separate(self):
        models, _ = self.request("/v1/models")
        self.assertEqual([entry["id"] for entry in models["data"]], [self.alias, self.model])
        model, _ = self.request("/v1/models/" + self.alias)
        self.assertEqual(model["id"], self.alias)
        caps, _ = self.request("/v1/capabilities")
        self.assertTrue(caps["api_product"]["responses"]["background"])
        for token in ("unrecognized", self.worker_key):
            self.request("/v1/responses", self.body, token=token, status=401)
        self.request("/v1/responses", self.body, remote=True, status=404)
        self.request("/v1/responses", self.body, headers={"Origin":"https://example.invalid"}, status=403)
        self.assertEqual(self.count(), 0)

    def test_connector_readiness_tracks_worker_contact_reply_and_route_pause(self):
        self.request("/work/reserve", {}, remote=True, token="unrecognized", status=401)
        initial, _ = self.request("/v1/readiness", status=503)
        self.assertEqual((initial["ready"], initial["code"]), (False, "connector_requires_worker"))
        self.request("/work/reserve", {}, remote=True)
        connected, _ = self.request("/v1/readiness")
        self.assertEqual((connected["ready"], connected["code"]), (True, "ready"))
        self.assertFalse(connected["provider_live_verified"])
        self.assertIsNone(connected["reply_seen_at"])

        self.request("/v1/responses", {**self.body, "background":True})
        self.finish()
        answered, _ = self.request("/v1/readiness")
        self.assertTrue(answered["ready"])
        self.assertTrue(answered["provider_live_verified"])
        self.assertIsNotNone(answered["reply_seen_at"])
        self.request("/v1/quota/" + self.model + "/pause", {})
        paused, _ = self.request("/v1/readiness", status=503)
        self.assertEqual((paused["ready"], paused["code"]), (False, "manual"))
        self.assertEqual(paused["reply_seen_at"], answered["reply_seen_at"])
        self.request("/v1/quota/" + self.model + "/resume", {})
        resumed, _ = self.request("/v1/readiness")
        self.assertTrue(resumed["ready"])

    def test_chat_alias_and_canonical_model_share_existing_replay_behavior(self):
        body = {"model":self.alias, "messages":[{"role":"user", "content":"기존 Chat 계약"}]}
        first, headers = self.request("/v1/chat/completions", body, key="chat-alias", status=504)
        self.assertEqual(first["error"]["code"], "still_running")
        job_id = first["error"]["job_id"]
        self.assertEqual(headers["X-Job-Id"], job_id)
        self.assertEqual(headers["Location"], "/v1/jobs/" + job_id)
        self.assertEqual((headers["X-Should-Retry"], headers["Retry-After"]), ("true", "1"))
        pending, _ = self.request(headers["Location"])
        self.assertEqual((pending["id"], pending["state"]), (job_id, "queued"))
        canonical, _ = self.request("/v1/chat/completions", {**body, "model":self.model},
                                    key="chat-alias", status=504)
        self.assertEqual(canonical["error"]["job_id"], job_id)
        self.assertEqual(self.finish("Chat 답변")[0], job_id)
        result, _ = self.request("/v1/chat/completions", body, key="chat-alias")
        self.assertEqual(result["choices"][0]["message"]["content"], "Chat 답변")
        self.assertEqual(result["model"], self.model)
        self.assertNotIn("usage", result)
        stream, _ = self.request("/v1/chat/completions", {**body, "stream":True}, key="chat-alias")
        self.assertTrue(stream.endswith(b"data: [DONE]\n\n"))
        self.assertEqual(self.db.quota()[self.model]["local_dispatches_5h"], 1)

    def test_sync_response_waits_for_real_worker_and_retrieves_the_same_result(self):
        self.owner.chat_wait = 3
        submitted = threading.Event()
        original = self.db.submit

        def signal(*args, **kwargs):
            result = original(*args, **kwargs)
            submitted.set()
            return result
        body = {**self.body, "instructions":"한국어로 답하세요.", "metadata":{"source":"loopback"}}
        with mock.patch.object(self.db, "submit", side_effect=signal), cf.ThreadPoolExecutor(1) as pool:
            future = pool.submit(self.request, "/v1/responses", body)
            self.assertTrue(submitted.wait(3))
            job_id, received = self.finish()
            response, headers = future.result(timeout=5)
        self.assertIn("한국어로 답하세요.", received["input"])
        self.assertEqual(response["id"], "resp_" + job_id)
        self.assertEqual(response["model"], self.model)
        self.assertEqual(response["status"], "completed")
        self.assertEqual(response["metadata"], {"source":"loopback"})
        self.assertIsNone(response["usage"])
        retrieved, _ = self.request(headers["Location"])
        self.assertEqual(retrieved, response)
        self.assertEqual(self.count(), 1)

    def test_background_retrieval_and_keyless_alias_replay_use_one_dispatch(self):
        body = {**self.body, "background":True, "metadata":{"fixture":"background"}}
        first, headers = self.request("/v1/responses", body)
        self.assertEqual(first["status"], "queued")
        pending, _ = self.request(headers["Location"])
        self.assertEqual(pending, first)
        alternate = {**body, "model":self.model,
                     "input":[{"role":"user", "content":[{"type":"input_text", "text":body["input"]}]}]}
        replay, _ = self.request("/v1/responses", alternate)
        self.assertEqual(replay, first)
        self.finish("완료된 background 답변")
        completed, _ = self.request(headers["Location"])
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["output"][0]["content"][0]["text"], "완료된 background 답변")
        final_replay, _ = self.request("/v1/responses", body)
        self.assertEqual(final_replay, completed)
        self.assertEqual(self.db.quota()[self.model]["local_dispatches_5h"], 1)

    def test_background_cancel_accepts_zero_or_absent_length_and_is_idempotent(self):
        created, headers = self.request("/v1/responses", {**self.body, "background":True})
        location = headers["Location"]
        cancelled, _ = self.request(location + "/cancel", method="POST")
        self.assertEqual((cancelled["id"], cancelled["status"]), (created["id"], "cancelled"))
        conn = http.client.HTTPConnection("127.0.0.1", self.owner.server_port, timeout=5)
        try:
            conn.putrequest("POST", location + "/cancel")
            conn.putheader("Authorization", "Bearer " + self.owner_key)
            conn.endheaders()  # Official cancel has no body, Content-Type or required Content-Length.
            answer = conn.getresponse()
            self.assertEqual(answer.status, 200)
            self.assertEqual(json.loads(answer.read()), cancelled)
        finally:
            conn.close()
        repeated, _ = self.request(location + "/cancel", {})
        self.assertEqual(repeated, cancelled)
        offer, _ = self.request("/work/reserve", {}, remote=True)
        self.assertFalse(offer["available"])
        self.assertEqual(self.count(), 1)

    def test_cancel_rejects_chunked_and_malformed_bodies_and_sync_responses(self):
        _, headers = self.request("/v1/responses", {**self.body, "background":True})
        cancel = headers["Location"] + "/cancel"
        error, _ = self.request(cancel, method="POST", headers={"Transfer-Encoding":"chunked"}, status=400)
        self.assertEqual(error["error"]["code"], "unsupported_encoding")
        error, _ = self.request(cancel, b"{", status=400)
        self.assertEqual(error["error"]["code"], "malformed_json")
        _, sync_headers = self.request("/v1/responses", {**self.body, "input":"동기 취소 거절"}, status=504)
        error, _ = self.request(sync_headers["Location"] + "/cancel", method="POST", status=400)
        self.assertEqual(error["error"]["code"], "response_not_background")
        self.assertEqual(self.count(), 2)

    def test_held_sse_preserves_response_metadata_and_typed_sequence_on_replay(self):
        body = {**self.body, "stream":True, "metadata":{"source":"held HTTP"}}
        response = self.open_stream(body)
        location = response.getheader("Location")
        self.finish("첫 줄\n둘째 줄")
        received = events(response.read())
        self.assertEqual([event["sequence_number"] for event in received], list(range(9)))
        final = received[-1]["response"]
        self.assertEqual(final["metadata"], body["metadata"])
        self.assertEqual(final["output"][0]["content"][0]["text"], "첫 줄\n둘째 줄")
        replay, _ = self.request("/v1/responses", body)
        self.assertEqual(events(replay), received)
        stored, _ = self.request(location)
        self.assertEqual(stored, final)
        self.assertEqual(self.db.quota()[self.model]["local_dispatches_5h"], 1)

    def test_held_failure_is_a_responses_error_event_and_durable_failure(self):
        response = self.open_stream({**self.body, "stream":True})
        location = response.getheader("Location")
        self.finish(outcome="failed")
        received = events(response.read())
        self.assertEqual(len(received), 1)
        self.assertEqual((received[0]["type"], received[0]["sequence_number"], received[0]["code"]),
                         ("error", 0, "failed"))
        stored, _ = self.request(location)
        self.assertEqual(stored["status"], "failed")
        self.assertEqual(stored["error"]["code"], "server_error")
        self.assertIsNone(stored["usage"])

    def test_unsupported_wire_modes_reject_without_enqueue_and_opt_in_is_required(self):
        for extra in ({"store":False}, {"previous_response_id":"resp_previous"},
                      {"tools":[{"type":"function", "name":"unsupported"}]},
                      {"text":{"format":{"type":"json_object"}}}):
            error, _ = self.request("/v1/responses", {**self.body, **extra}, status=400)
            self.assertTrue(error["error"]["type"])
            self.assertTrue(error["error"]["message"])
        self.assertEqual(self.count(), 0)
        self.owner.product = False
        self.request("/v1/responses", self.body, status=404)
        models, _ = self.request("/v1/models")
        self.assertEqual([entry["id"] for entry in models["data"]], [self.model])
        body = {"model":self.alias, "messages":[{"role":"user", "content":"별칭은 선택적"}]}
        error, _ = self.request("/v1/chat/completions", body, status=400)
        self.assertEqual(error["error"]["code"], "invalid_model_or_role")
        self.assertEqual(self.count(), 0)

    if hasattr(Ledger, "set_plan_consent"):
        def test_duet_consent_epoch_is_pinned_at_submission_and_policy_is_preserved(self):
            body = {**self.body, "background":True}
            epoch = self.db.policy_snapshot()["duet_consent_epoch"]
            self.request("/work/reserve", {}, remote=True)
            self.db.set_plan_consent(False)
            status, _ = self.request("/v1/readiness", status=503)
            self.assertEqual((status["ready"], status["code"]), (False, "duet_credit_source_unverified"))
            blocked, _ = self.request("/v1/responses", body, status=403)
            self.assertEqual(blocked["error"]["code"], "duet_credit_source_unverified")
            self.db.set_plan_consent(True)
            stale, _ = self.request("/v1/responses", body, headers={"X-Duet-Consent":epoch}, status=403)
            self.assertEqual(stale["error"]["code"], "duet_consent_changed")
            self.assertEqual(self.count(), 0)
            current = self.db.policy_snapshot()["duet_consent_epoch"]
            response, _ = self.request("/v1/responses", body, headers={"X-Duet-Consent":current})
            self.assertEqual(response["status"], "queued")

    if MODELS[0] == "musemation":
        def test_muse_transport_pin_is_checked_before_responses_submission(self):
            body = {**self.body, "background":True}
            error, _ = self.request("/v1/responses", body, headers={"X-Muse-Transport":"gadget"}, status=409)
            self.assertEqual(error["error"]["code"], "muse_transport_changed")
            self.assertEqual(self.count(), 0)
            response, _ = self.request("/v1/responses", body, headers={"X-Muse-Transport":"connector"})
            self.assertEqual(response["status"], "queued")


if __name__ == "__main__":
    unittest.main()
