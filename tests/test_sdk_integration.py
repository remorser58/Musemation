"""Optional real OpenAI Python SDK probe against disposable loopback endpoints.

Install the client dependency outside the tests, then run from the repository root:
    PYTHONPATH=. python3 -B tests/test_sdk_integration.py -v

The normal standard-library suite has no SDK dependency and defines no SDK tests
when the package is absent. This file never installs packages, reads owner keys,
or calls a provider. The explicit probe command below refuses an absent SDK.

Contract sources:
https://github.com/openai/openai-python
https://github.com/openai/openai-python/blob/main/examples/responses/streaming.py
"""
import concurrent.futures as cf
import importlib.util
from pathlib import Path
import secrets
import tempfile
import threading
import unittest
from unittest import mock

from ledger import Ledger, MODELS
from server import Endpoint


HAS_SDK = importlib.util.find_spec("openai") is not None

if HAS_SDK:
    import openai

    class SDKIntegrationTests(unittest.TestCase):
        def setUp(self):
            temporary = tempfile.TemporaryDirectory()
            self.addCleanup(temporary.cleanup)
            self.model = MODELS[0]
            self.alias = "duet2api" if self.model == "duetomation" else "muse2api"
            self.db = Ledger(Path(temporary.name) / "jobs.sqlite3", create=True)
            if hasattr(self.db, "set_plan_consent"):
                self.db.set_plan_consent(True)
            key = secrets.token_hex(32)
            self.server = Endpoint(0, self.db, {"owner":key}, True,
                                   chat_wait=3, keyless=True, product=True)
            thread = threading.Thread(target=self.server.serve_forever, args=(.02,), daemon=True)
            thread.start()

            def stop():
                self.db.halt()
                self.server.shutdown()
                self.server.server_close()
                thread.join(2)
            self.addCleanup(stop)

            def local_only(request):
                self.assertEqual((request.url.scheme, request.url.host, request.url.port),
                                 ("http", "127.0.0.1", self.server.server_port))
            # OpenAI's current client uses HTTPX2; earlier releases expose HTTPX.
            # Use the installed SDK's own default client class for either version.
            client_type = (getattr(openai, "DefaultHttpx2Client", None)
                           or getattr(openai, "DefaultHttpxClient"))
            transport = client_type(trust_env=False, follow_redirects=False,
                                    event_hooks={"request":[local_only]})
            self.client = openai.OpenAI(
                api_key=key, base_url="http://127.0.0.1:" + str(self.server.server_port) + "/v1",
                organization="offline-fixture", project="offline-fixture",
                max_retries=0, timeout=5, http_client=transport)
            self.addCleanup(self.client.close)

        def finish(self, output="SDK 합성 답변", outcome="completed"):
            offer = self.db.offer(self.model)
            self.assertTrue(offer["available"])
            self.db.accept(self.model, offer["id"], offer["ticket"])
            self.db.finish(self.model, offer["id"], offer["ticket"], outcome,
                           output if outcome == "completed" else None)
            return offer["id"]

        def completed_call(self, call, **kwargs):
            submitted = threading.Event()
            original = self.db.submit

            def signal(*args, **options):
                result = original(*args, **options)
                submitted.set()
                return result
            with mock.patch.object(self.db, "submit", side_effect=signal), cf.ThreadPoolExecutor(1) as pool:
                pending = pool.submit(call, **kwargs)
                self.assertTrue(submitted.wait(3))
                self.finish()
                return pending.result(timeout=5)

        def test_sdk_models_sync_responses_and_chat_alias(self):
            models = self.client.models.list()
            self.assertEqual([item.id for item in models.data], [self.alias, self.model])
            answer = self.completed_call(self.client.responses.create, model=self.alias,
                                         input="SDK 동기 질문", metadata={"probe":"sdk"})
            self.assertEqual(answer.status, "completed")
            self.assertEqual(answer.output_text, "SDK 합성 답변")
            self.assertEqual(answer.metadata, {"probe":"sdk"})
            self.assertIsNone(answer.usage)
            chat = self.completed_call(self.client.chat.completions.create, model=self.alias,
                                       messages=[{"role":"user", "content":"SDK Chat 질문"}])
            self.assertEqual(chat.choices[0].message.content, "SDK 합성 답변")
            self.assertEqual(chat.model, self.model)
            self.assertIsNone(chat.usage)

        def test_keyed_chat_timeout_is_an_error_and_retry_returns_the_same_job(self):
            self.server.chat_wait = 0
            request = dict(model=self.alias, messages=[{"role":"user", "content":"Wait for the worker"}],
                           extra_headers={"Idempotency-Key":"sdk-wait"})
            with self.assertRaises(openai.APIStatusError) as caught:
                self.client.chat.completions.create(**request)
            self.assertEqual(caught.exception.status_code, 504)
            error = caught.exception.response.json()["error"]
            self.assertEqual(error["code"], "still_running")
            self.assertEqual(self.finish("delayed answer"), error["job_id"])
            answer = self.client.chat.completions.create(**request)
            self.assertEqual(answer.choices[0].message.content, "delayed answer")
            self.assertEqual(self.db.quota()[self.model]["local_dispatches_5h"], 1)

        def test_sdk_background_retrieval_and_bodyless_idempotent_cancel(self):
            pending = self.client.responses.create(model=self.alias, input="SDK background 질문",
                                                   background=True, metadata={"probe":"cancel"})
            self.assertEqual(pending.status, "queued")
            self.assertEqual(self.client.responses.retrieve(pending.id).metadata, {"probe":"cancel"})
            cancelled = self.client.responses.cancel(pending.id)
            self.assertEqual((cancelled.id, cancelled.status), (pending.id, "cancelled"))
            again = self.client.responses.cancel(pending.id)
            self.assertEqual(again.model_dump(), cancelled.model_dump())
            self.assertFalse(self.db.offer(self.model)["available"])

        def test_sdk_raw_and_aggregated_responses_streams(self):
            with self.client.responses.create(model=self.alias, input="SDK raw stream", stream=True) as stream:
                self.finish("첫 줄\n둘째 줄")
                received = list(stream)
            self.assertEqual([event.sequence_number for event in received], list(range(9)))
            self.assertEqual(received[-1].type, "response.completed")
            self.assertEqual(received[-1].response.output_text, "첫 줄\n둘째 줄")
            with self.client.responses.stream(model=self.alias, input="SDK aggregated stream",
                                              metadata={"probe":"aggregate"}) as stream:
                self.finish("SDK 스트림 집계")
                received = list(stream)
                final = stream.get_final_response()
            self.assertEqual(final.output_text, "SDK 스트림 집계")
            self.assertEqual(final.metadata, {"probe":"aggregate"})
            self.assertIsNone(final.usage)
            self.assertTrue(any(event.type == "response.output_text.delta" for event in received))

        def test_sdk_full_transcript_and_keyless_replay_keep_identity(self):
            first = self.completed_call(self.client.responses.create, model=self.alias, input="첫 질문")
            replay = self.client.responses.create(
                model=self.model, input=[{"role":"user", "content":[{"type":"input_text", "text":"첫 질문"}]}])
            self.assertEqual(replay.id, first.id)
            history = [{"role":"user", "content":"첫 질문"},
                       *[message.model_dump(exclude_none=True) for message in first.output],
                       {"role":"user", "content":"후속 질문"}]
            followup = self.client.responses.create(model=self.alias, input=history, background=True)
            self.assertNotEqual(followup.id, first.id)
            self.assertEqual(followup.status, "queued")
            self.assertEqual(self.db.quota()[self.model]["local_dispatches_5h"], 1)
            self.client.responses.cancel(followup.id)

        def test_sdk_errors_preserve_http_and_stream_failure_contracts(self):
            with self.assertRaises(openai.BadRequestError) as caught:
                self.client.responses.create(model=self.alias, input="unsupported", store=False)
            self.assertEqual(caught.exception.status_code, 400)
            self.assertEqual(caught.exception.response.json()["error"]["code"], "responses_store_required")
            self.assertEqual(self.db.quota()[self.model]["active"], {})
            with self.client.responses.create(model=self.alias, input="SDK failure", stream=True) as stream:
                self.finish(outcome="failed")
                events = list(stream)
            # Responses exposes flat typed error events. HTTP errors still raise above.
            self.assertEqual([event.type for event in events], ["error"])
            self.assertEqual(events[0].code, "failed")
            self.assertEqual(events[0].sequence_number, 0)
            self.assertIsInstance(events[0].message, str)
            self.assertTrue(events[0].message)
            self.assertEqual(self.db.quota()[self.model]["local_dispatches_5h"], 1)


if __name__ == "__main__":
    if not HAS_SDK:
        raise SystemExit("This optional probe needs the OpenAI Python SDK installed outside the tests.")
    print("OpenAI Python SDK", openai.__version__, "- loopback fixtures only")
    unittest.main()

