"""A stored, text-only Responses facade over the existing durable job ledger.

Wire shapes follow the official Responses create, retrieve, cancel and streaming docs:
https://developers.openai.com/api/reference/resources/responses/methods/create
https://developers.openai.com/api/reference/resources/responses/methods/cancel
https://developers.openai.com/api/reference/resources/responses/streaming-events

The provider supplies a final text answer, not token events or token counts. Streams
therefore release typed events only after that answer has been durably recorded.
"""
import json
import re

from ledger import FINAL, PROMPT_BYTES, digest, require, valid_text


HINTS = {
    "unsupported_responses_fields": "This Responses endpoint accepts text input, instructions, stream, "
                                   "background, store=true and metadata. Remove unsupported controls.",
    "responses_history_unsupported": "Send the full text transcript in input. previous_response_id and "
                                     "conversation continuation are not supported.",
    "responses_store_required": "This endpoint keeps durable jobs and results. Omit store or set it to true; "
                                "store=false is not supported.",
    "responses_text_only": "Use text messages with input_text content, or previous assistant output_text. "
                           "Images, files, tool calls, annotations and reasoning items are not supported.",
    "responses_format_unsupported": "Use text.format.type=text. Structured output and verbosity controls "
                                    "are not supported.",
    "responses_include_unsupported": "Omit include or send an empty list. Additional provider data is unavailable.",
    "responses_truncation_unsupported": "Use truncation=disabled. Shorten the supplied transcript yourself.",
    "invalid_response_metadata": "metadata must be an object of at most 16 string pairs; keys are at most "
                                 "64 characters and values at most 512 characters, without NUL characters.",
    "response_not_found": "Use the resp_ id returned by POST /v1/responses on this server.",
    "response_metadata_conflict": "This idempotency key already has different Responses settings. "
                                  "Use its original settings or a new key for a new request.",
    "response_not_background": "Only responses created with background=true can use the cancellation endpoint.",
    "responses_query_unsupported": "Retrieve a response by its exact /v1/responses/resp_... path. "
                                   "Streaming retrieval and starting_after are not supported.",
    "responses_method_not_allowed": "Use GET to retrieve a response and POST to create or cancel one.",
}
FIELDS = {"model", "input", "instructions", "stream", "background", "store", "metadata",
          "previous_response_id", "conversation", "tools", "tool_choice", "parallel_tool_calls",
          "text", "include", "truncation"}
INTRO = ("The task is to write the next assistant message of the conversation below, in reply to its last "
         "user message. The system and developer messages are the requester's standing instructions, and "
         "the earlier turns are context. Give the reply alone.\n")
RESPONSE_PATH = re.compile(r"/v1/responses/resp_([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-"
                           r"[0-9a-f]{4}-[0-9a-f]{12})(/cancel)?")
RECORDS = ("CREATE TABLE IF NOT EXISTS response_records("
           "job TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, settings TEXT NOT NULL, auto_key TEXT)")


def _content(value, role):
    if isinstance(value, str):
        return valid_text(value, 1 << 20, "invalid_message_content")
    require(isinstance(value, list) and 1 <= len(value) <= 128, "responses_text_only")
    parts = []
    for part in value:
        require(isinstance(part, dict), "responses_text_only")
        kind = part.get("type")
        if kind == "input_text":
            require(set(part) == {"type", "text"}, "responses_text_only")
        else:
            require(kind == "output_text" and role == "assistant" and {"type", "text"} <= set(part)
                    <= {"type", "text", "annotations", "logprobs"}
                    and part.get("annotations", []) == [] and part.get("logprobs", []) == [],
                    "responses_text_only")
        parts.append(valid_text(part.get("text"), 1 << 20, "invalid_message_content"))
    return "\n".join(parts)


def _turn(part):
    require(isinstance(part, dict) and {"role", "content"} <= set(part)
            <= {"role", "content", "type", "id", "status", "phase"}, "responses_text_only")
    role = part["role"]
    require(role in ("system", "developer", "user", "assistant")
            and part.get("type", "message") == "message", "responses_text_only")
    if "id" in part:
        require(role == "assistant" and isinstance(part["id"], str)
                and 1 <= len(part["id"]) <= 128 and "\0" not in part["id"], "responses_text_only")
    if "status" in part:
        require(part["status"] in ("completed", "incomplete", "in_progress"), "responses_text_only")
    turn = {"role":role, "content":_content(part["content"], role)}
    if part.get("phase") is not None:
        require(role == "assistant" and part["phase"] in ("commentary", "final_answer"),
                "responses_text_only")
        turn["phase"] = part["phase"]
    return turn


def parse(data):
    """Return (job request, stream, response settings), all validated before submission.

    Key order, string versus input_text spelling, and returned message IDs do not
    change a transcript's identity. Stream is a view of a job, not a new dispatch.
    """
    require(isinstance(data, dict) and set(data) <= FIELDS, "unsupported_responses_fields")
    require(data.get("previous_response_id") is None and data.get("conversation") is None,
            "responses_history_unsupported")
    require(data.get("store", True) is True, "responses_store_required")
    require(data.get("tools") in (None, []) and data.get("tool_choice") in (None, "none", "auto")
            and data.get("parallel_tool_calls", False) is False, "tools_unsupported")
    require(data.get("text") in (None, {}, {"format":{"type":"text"}}), "responses_format_unsupported")
    require(data.get("include") in (None, []), "responses_include_unsupported")
    require(data.get("truncation") in (None, "disabled"), "responses_truncation_unsupported")
    stream, background = data.get("stream", False), data.get("background", False)
    require(type(stream) is bool and type(background) is bool)
    instructions = data.get("instructions")
    if instructions is not None:
        valid_text(instructions, PROMPT_BYTES, "invalid_message_content")
    metadata = data.get("metadata")
    metadata = {} if metadata is None else metadata
    require(isinstance(metadata, dict) and len(metadata) <= 16 and all(
        isinstance(k, str) and isinstance(v, str) and len(k) <= 64 and len(v) <= 512
        and "\0" not in k and "\0" not in v for k, v in metadata.items()), "invalid_response_metadata")
    try:
        json.dumps(metadata, ensure_ascii=False).encode("utf-8")
    except UnicodeError:
        require(False, "invalid_response_metadata")
    raw = data.get("input")
    if isinstance(raw, str):
        turns = [{"role":"user", "content":valid_text(raw, 1 << 20, "invalid_message_content")}]
    else:
        require(isinstance(raw, list) and 1 <= len(raw) <= 128, "invalid_messages")
        turns = [_turn(part) for part in raw]
    if instructions is not None:
        turns.insert(0, {"role":"developer", "content":instructions})
    require(len(turns) <= 128, "invalid_messages")
    require(turns[-1]["role"] == "user", "last_user_message_required")
    prompt = INTRO + json.dumps(turns, ensure_ascii=False, separators=(",", ":"))
    require(len(prompt.encode("utf-8")) <= PROMPT_BYTES, "context_length_exceeded")
    return ({"model":data.get("model"), "prompt":prompt}, stream,
            {"background":background, "instructions":instructions, "metadata":dict(sorted(metadata.items()))})


def _remember(db, job, settings, auto_key):
    """Bind metadata before a response ID is returned. Replays recover the submit/bind gap.

    This additive table does not change the ledger version or dispatch state. A
    failed bind cannot resend a job: a retry first finds the same durable submit.
    """
    fingerprint = digest(settings)
    encoded = json.dumps(settings, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    with db.tx() as conn:
        conn.execute(RECORDS)
        old = conn.execute("SELECT fingerprint,settings,auto_key FROM response_records WHERE job=?",
                           (job["id"],)).fetchone()
        if old:
            require(old["fingerprint"] == fingerprint, "response_metadata_conflict", 409)
            return json.loads(old["settings"]), old["auto_key"]
        conn.execute("INSERT INTO response_records(job,fingerprint,settings,auto_key) VALUES(?,?,?,?)",
                     (job["id"], fingerprint, encoded, auto_key))
    return settings, auto_key


def _load(db, job_id):
    with db.tx(read_only=True) as conn:
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='response_records'").fetchone()
        require(exists is not None, "response_not_found", 404)
        row = conn.execute("SELECT settings,auto_key FROM response_records WHERE job=?", (job_id,)).fetchone()
        require(row is not None, "response_not_found", 404)
        return json.loads(row["settings"]), row["auto_key"]


def _response(job):
    settings = job.get("response_settings", {})
    state = job["state"]
    status = {"queued":"queued", "offered":"queued", "running":"in_progress",
              "completed":"completed", "cancelled":"cancelled"}.get(state, "failed")
    error = None
    if status == "failed":
        messages = {
            "failed":"The worker reported a failure; the request was not resent.",
            "uncertain":"Delivery could not be confirmed; the request will not be resent automatically.",
            "expired":"The request expired before delivery.",
            "quota_exhausted":"The provider reported its usage limit.",
            "login_required":"The provider account requires sign-in.",
        }
        error = {"code":"rate_limit_exceeded" if state == "quota_exhausted" else "server_error",
                 "message":messages.get(state, "The response could not be completed.")}
    output = []
    if state == "completed":
        output = [{"id":"msg_" + job["id"], "type":"message", "status":"completed", "role":"assistant",
                   "content":[{"type":"output_text", "text":job["output"], "annotations":[], "logprobs":[]}]}]
    return {"id":"resp_" + job["id"], "object":"response", "created_at":job["created_at"],
            "completed_at":job["ended_at"] if state == "completed" else None,
            "status":status, "model":job["model"], "background":settings.get("background", False),
            "error":error, "incomplete_details":None, "instructions":settings.get("instructions"),
            "output":output, "usage":None, "store":True, "metadata":settings.get("metadata", {}),
            "previous_response_id":None, "tools":[], "tool_choice":"none", "parallel_tool_calls":False,
            "text":{"format":{"type":"text"}}, "truncation":"disabled",
            "max_output_tokens":None, "temperature":None, "top_p":None}


def _frame(kind, sequence, **values):
    body = {"type":kind, **values, "sequence_number":sequence}
    return "event: " + kind + "\ndata: " + json.dumps(body, ensure_ascii=False, separators=(",", ":")) + "\n\n"


def completion(job, stream):
    response = _response(job)
    if not stream:
        return response
    require(job["state"] == "completed", "still_running", 504)
    initial = {**response, "status":"in_progress", "completed_at":None, "output":[]}
    message = response["output"][0]
    part = message["content"][0]
    location = {"item_id":message["id"], "output_index":0, "content_index":0}
    events = [
        _frame("response.created", 0, response=initial),
        _frame("response.in_progress", 1, response=initial),
        _frame("response.output_item.added", 2, output_index=0,
               item={**message, "status":"in_progress", "content":[]}),
        _frame("response.content_part.added", 3, **location, part={**part, "text":""}),
        _frame("response.output_text.delta", 4, **location, delta=part["text"], logprobs=[]),
        _frame("response.output_text.done", 5, **location, text=part["text"], logprobs=[]),
        _frame("response.content_part.done", 6, **location, part=part),
        _frame("response.output_item.done", 7, output_index=0, item=message),
        _frame("response.completed", 8, response=response),
    ]
    return "".join(events).encode("utf-8")


def stream_error(body):
    error = body["error"]
    return _frame("error", 0, code=error.get("code"), message=error["message"],
                  param=error.get("param")).encode("utf-8")


def route(handler, data, *, failure, error_body):
    """Handle the Responses paths; return False for paths belonging to another API."""
    path, db = handler.path, handler.server.store
    if path != "/v1/responses" and not path.startswith("/v1/responses/"):
        return False
    handler.api_stream_error = stream_error
    require("?" not in path, "responses_query_unsupported")

    def headers(job):
        response_id = "resp_" + job["id"]
        return {"X-Job-Id":job["id"], "X-Response-Id":response_id,
                "Location":"/v1/responses/" + response_id}

    def render(job, settings, stream=False):
        return completion({**job, "response_settings":settings}, stream)

    def snapshot(job, settings, automatic):
        tell = automatic is not None and job["state"] in FINAL and job["state"] != "completed" and not handler.gone()
        handler.send(200, render(job, settings), headers(job))
        if tell:
            db.told(automatic)

    if path != "/v1/responses":
        match = RESPONSE_PATH.fullmatch(path)
        require(match is not None, "response_not_found", 404)
        job_id, cancel = match.groups()
        method = "POST" if cancel else "GET"
        if handler.command != method:
            handler.send(405, error_body(405, "responses_method_not_allowed"), {"Allow":method})
            return True
        settings, automatic = _load(db, job_id)
        if cancel:
            require(data == {})
            require(settings["background"], "response_not_background")
            job = db.cancel(job_id)
        else:
            job = db.get(job_id)
        snapshot(job, settings, automatic)
        return True

    require(handler.command == "POST", "post_only", 405)
    request, stream, settings = parse(data)
    account = handler.header("X-Worker-Account", None)
    if account is not None:
        request["account"] = account
    key = handler.header("Idempotency-Key", None)
    keyless = key is None and handler.server.keyless
    if keyless:
        # Metadata and background mode are part of this API request's identity, but
        # are never inserted into the model's prompt. auto_key only uses this hash
        # to find its durable key; submit receives the actual validated transcript.
        key = db.auto_key({"model":request["model"], "prompt":"Responses identity " + digest([request, settings])})
    # Duet's optional consent epoch is checked inside the same transaction as
    # submission, so a terminal policy change cannot race this API request.
    if hasattr(db, "set_plan_consent"):
        job, _ = db.submit(key or "", request, handler.header("X-Duet-Consent", None))
    else:
        job, _ = db.submit(key or "", request)
    settings, automatic = _remember(db, job, settings, key if keyless else None)
    extra = headers(job)
    if settings["background"] and not stream:
        snapshot(job, settings, automatic)
        return True
    if stream and job["state"] not in FINAL and handler.hold(
            automatic, job, extra, completion=lambda current, as_stream:render(current, settings, as_stream),
            stream_error=stream_error):
        return True
    job = db.get(job["id"], handler.server.chat_wait)
    if job["state"] == "completed":
        handler.send(200, render(job, settings, stream), extra)
        return True
    status, body = failure(job)
    if status == 504:
        extra.update({"X-Should-Retry":"true", "Retry-After":"1"})
    tell = automatic is not None and status != 504 and not handler.gone()
    handler.send(status, body, extra)
    if tell:
        db.told(automatic)
    return True
