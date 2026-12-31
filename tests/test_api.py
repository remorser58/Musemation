"""Use only ephemeral loopback ports, disposable keys and local synthetic answers."""
import ast
import concurrent.futures as cf
import http.client
import json
import hashlib
import sqlite3
from workspace import REASONS, Workspace, confinement
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from unittest.mock import patch

import host_os
import ledger
from ledger import PROMPT_BYTES, VERSION, Ledger
from server import Endpoint, account_key, device_once, keys, worker_account


class APIHarness(unittest.TestCase):
    account_ids = ()

    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        # macOS links /var to /private/var. Workspace roots must be resolved paths.
        self.home = Path(td.name).resolve()
        store = self.home / "jobs.sqlite3"
        self.auth = keys(self.home, True)
        self.db = Ledger(store, create=True)
        if self.account_ids:
            for account in self.account_ids:
                account_key(self.home, account)
            self.auth = keys(self.home)
            accounts = tuple(worker_account(name) for name in self.auth if name != "owner")
            self.db = Ledger(store, accounts=accounts)
        self.model = "musemation"
        self.owner = Endpoint(0,self.db,{"owner":self.auth["owner"]}, True,chat_wait=0)
        self.remote = Endpoint(0,self.db,{name:key for name,key in self.auth.items() if name != "owner"},False,
                               public_host="tools.example.test")
        for service in (self.owner,self.remote):
            t = threading.Thread(target=service.serve_forever,args=(.02,),daemon=True)
            t.start()
            self.addCleanup(service.server_close)
            self.addCleanup(service.shutdown)
        self.job = {"model":self.model,"prompt":"한국어 검토","role":"reviewer"}
        self.chat = {"model":self.model, "messages":[{"role":"user","content":"번역해 줘"}]}

    def call(self, path, data=None, who="owner", *, remote=False, status=200, hdr=None, key=None):
        endpoint = self.remote if remote else self.owner
        h = {"Authorization":"Bearer "+self.auth[who],"Content-Type":"application/json"}
        if key is not None:
            h["Idempotency-Key"] = key
        h.update(hdr or {})
        conn = http.client.HTTPConnection("127.0.0.1",endpoint.server_port,timeout=5)
        try:
            body = None if data is None else data if type(data) is bytes else json.dumps(data).encode()
            conn.request("GET" if data is None else "POST",path,body,headers=h)
            r = conn.getresponse()
            value = r.read()
            self.assertEqual(r.status,status,value[:100])
            if status >= 400 or status == 202:
                self.assertEqual(r.getheader("X-Should-Retry"),"false")
            if r.getheader("Content-Type").startswith("text/event-stream"):
                return value.decode()
            return json.loads(value) if value else None
        finally:
            conn.close()

    def worker(self, action, data, model=None, **kw):
        return self.call("/work/"+action, data, model or self.model, remote=True, **kw)

    def rpc(self, method, params, model=None):
        data = {"jsonrpc":"2.0","method":method,"params":params,"id":7}
        return self.call("/mcp",data,model or self.model,remote=True)["result"]

    def tool(self, name, args=None):
        r = self.rpc("tools/call",{"name":name,"arguments":args or {}})
        self.assertFalse(r["isError"])
        return json.loads(r["content"][0]["text"])

    def complete(self, model, text):
        a = self.worker("reserve",{},model)
        proof = {k:a[k] for k in ("id","ticket")}
        self.worker("receive",proof,model)
        self.worker("report",{**proof,"outcome":"completed","output":text},model)


class APITests(APIHarness):
    def test_key_port_and_origin_separation(self):
        self.call("/v1/models",who=self.model,status=401)
        self.call("/v1/models",remote=True,status=401)
        self.call("/v1/jobs",self.job,self.model,remote=True,status=404)
        self.call("/work/reserve",{},status=404)
        self.call("/v1/quota",hdr={"Host":"tools.example.test"},status=403)
        self.worker("reserve",{},hdr={"Origin":"https://unknown.invalid"},status=403)
        self.worker("reserve",{},hdr={"Host":"bad.example.test"},status=403)
        self.worker("reserve",{},hdr={"Host":"tools.example.test"})
        self.call("/mcp",None,self.model,remote=True,status=405)
        self.call("/v1/quota",hdr={"Authorization":"Bearer guess"},status=401)
        self.assertEqual([x["id"] for x in self.call("/v1/models")["data"]],[self.model])
        self.assertFalse(self.call("/v1/capabilities")["fallback"])

    def test_mcp_round_trip_and_role_isolation(self):
        info = self.rpc("initialize",{"protocolVersion":"2025-06-18"})
        self.assertEqual(info["protocolVersion"],"2025-06-18")
        self.assertEqual([t["name"] for t in self.rpc("tools/list",{})["tools"]],
                         ["reserve","receive","report"])
        job = self.call("/v1/jobs",self.job,key="one",status=201)
        self.assertNotIn("prompt",job)
        self.call("/mcp",{"jsonrpc":"2.0","method":"tools/call","params":{"name":"reserve"}},
                  self.model,remote=True,status=202)
        a = self.tool("reserve")
        proof = {k:a[k] for k in ("id","ticket")}
        self.worker("receive",{**proof, "ticket":"wrong"},status=409)
        self.assertEqual(self.tool("receive",proof)["input"],self.job["prompt"])
        self.worker("receive",proof,status=409)
        out = self.tool("report",{**proof,"outcome":"completed","output":"검토됨"})
        self.assertEqual(out["id"],job["id"])
        result = self.call("/v1/jobs/"+job["id"]+"?wait=1")
        self.assertEqual(result["output"],"검토됨")
        self.assertNotIn("ticket",result)
        self.assertEqual(self.call("/v1/jobs",self.job,key="one"), result)
        self.call("/v1/jobs",{**self.job,"role":"worker"},key="one",status=409)

    def test_delayed_chat_and_sse_replay(self):
        path = "/v1/chat/completions"
        self.call(path,self.chat,status=400)
        self.call(path,{**self.chat,"tools":[{}]},key="a",status=400)
        self.assertFalse(self.worker("reserve",{},self.model)["available"])
        pending = self.call(path,self.chat,key="a",status=202)
        self.assertEqual(pending["state"],"queued")
        self.complete(self.model,"hello\n한글")
        result = self.call(path,self.chat,key="a")
        self.assertEqual(result["choices"][0]["message"]["content"],"hello\n한글")
        self.assertNotIn("usage",result)
        sse = self.call(path,{**self.chat,"stream":True},key="a")
        self.assertTrue(sse.endswith("data: [DONE]\n\n"))
        self.assertEqual(json.loads(sse.split("\n\n")[1][6:])["choices"][0]["delta"]["content"],
                         "hello\n한글")
        self.assertEqual(self.call("/v1/quota")[self.model]["local_dispatches_5h"],1)

    def test_direct_chat_across_wait(self):
        self.owner.chat_wait = 3
        with cf.ThreadPoolExecutor(1) as pool:
            result = pool.submit(self.call,"/v1/chat/completions",self.chat,key="now")
            for _ in range(100):
                if self.db.quota()[self.model]["active"].get("queued"):
                    break
                time.sleep(.01)
            self.complete(self.model,"answer")
            self.assertEqual(result.result()["choices"][0]["message"]["content"],"answer")

    def test_pause_resume_quota_and_cancel(self):
        job = self.call("/v1/jobs",self.job,key="one",status=201)
        self.assertIsNone(self.call("/v1/quota")[self.model]["remote_remaining"])
        self.call("/v1/quota/musemation/pause",{})
        self.call("/v1/jobs",self.job,key="two",status=409)
        self.assertEqual(self.worker("reserve",{})["reason"],"manual")
        self.call("/v1/quota/musemation/resume",{})
        self.assertEqual(self.call("/v1/jobs/"+job["id"]+"/cancel",{})["state"],"cancelled")
        self.assertFalse(self.worker("reserve",{})["available"])

    def test_invalid_requests_have_no_effect(self):
        for raw in (b'{"a":1,"a":2}',b'{"a":NaN}',b'{"a":1e999}',b'{',b'[]',b'{"x":"\\ud800"}'):
            self.call("/v1/jobs",raw,key="test",status=400)
        self.call("/v1/jobs",self.job,key="test",hdr={"Content-Type":"text/plain"},status=415)
        self.worker("reserve",{"model":self.model},status=400)
        self.assertFalse(self.worker("reserve",{})["available"])

    def test_stock_client_fields_error_envelope_and_contract(self):
        path = "/v1/chat/completions"
        stock = {"model":self.model, "temperature":0.2, "max_tokens":64, "user":"u", "stream":True,
                 "stream_options":{"include_usage":True}, "tools":[], "response_format":{"type":"text"},
                 "messages":[{"role":"system","content":"짧게"},
                             {"role":"user","content":[{"type":"text","text":"첫 줄"},
                                                       {"type":"text","text":"둘째 줄"}]}]}
        # The client asked for a stream, so the connection is held until the job ends, with its key too.
        held = http.client.HTTPConnection("127.0.0.1",self.owner.server_port,timeout=5)
        self.addCleanup(held.close)
        held.request("POST",path,json.dumps(stock).encode(),
                     {"Authorization":"Bearer "+self.auth["owner"],"Content-Type":"application/json",
                      "Idempotency-Key":"stock"})
        stream = held.getresponse()
        self.assertTrue(stream.getheader("Content-Type").startswith("text/event-stream"))
        offer = self.worker("reserve",{})
        proof = {k:offer[k] for k in ("id","ticket")}
        task = self.worker("receive",proof)
        self.assertIn('{"role":"user","content":"첫 줄\\n둘째 줄"}',task["input"])
        self.worker("report",{**proof,"outcome":"completed","output":"끝"})
        self.assertIn("끝",stream.read().decode())
        # Without stream a keyed request that is still waiting gets 202 and the job.
        plain = {k:v for k,v in stock.items() if k not in ("stream","stream_options")}
        self.assertEqual(self.call(path,plain,key="plain",status=202)["state"],"queued")
        waiting = self.worker("reserve",{})
        self.worker("receive",{k:waiting[k] for k in ("id","ticket")})
        self.worker("report",{**{k:waiting[k] for k in ("id","ticket")},"outcome":"completed","output":"끝"})
        half = {"role":"system","content":"가"*5600}
        for body, code in (({**self.chat,"tools":[{"type":"function"}]},"tools_unsupported"),
                           ({**self.chat,"response_format":{"type":"json_object"}},
                            "response_format_unsupported"),
                           ({**self.chat,"logprobs":True},"unsupported_chat_fields"),
                           ({**self.chat,"stream_options":{"include_usage":True}},
                            "invalid_stream_options"),
                           ({**self.chat,"messages":[{"role":"user","content":"a"*(PROMPT_BYTES+1)}]},
                            "context_length_exceeded"),
                           ({**self.chat,"messages":[half,{**half,"role":"user"}]},
                            "context_length_exceeded")):
            error = self.call(path,body,key="bad",status=400)["error"]
            self.assertEqual((error["code"],error["type"]),(code,"invalid_request_error"))
            self.assertNotIn(error["message"],(code,code.replace("_"," ")))
        denied = self.call("/v1/quota",hdr={"Authorization":"Bearer guess"},status=401)["error"]
        self.assertEqual((denied["code"],denied["type"]),("unauthorized","authentication_error"))
        missing = self.call("/v1/jobs/"+"0"*8+"-0000-0000-0000-"+"0"*12,status=404)["error"]
        self.assertEqual((missing["code"],missing["type"]),("job_not_found","invalid_request_error"))
        cap = self.call("/v1/capabilities")
        self.assertEqual((cap["object"],cap["version"]),(self.model+".capabilities",VERSION))
        self.assertEqual(cap["limits"]["prompt_bytes"],PROMPT_BYTES)
        self.assertEqual((cap["idempotency"]["required"],"temperature" in cap["chat_controls_ignored"]),
                         (True,True))
        import client
        hello = client.MCP().handle({"jsonrpc":"2.0","id":1,"method":"initialize",
                                     "params":{"protocolVersion":"2025-11-25"}})
        self.assertEqual(hello["result"]["serverInfo"]["version"],VERSION)

    def test_every_error_code_names_a_next_step(self):
        # Read from the syntax tree: the code argument of each require, Problem and valid_text call.
        import server
        root, codes, computed = Path(server.__file__).parent, set(), set()
        position = {"require":1, "Problem":1, "valid_text":2}
        for path in sorted(root.glob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                name = isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", None))
                if name not in position:
                    continue
                arg = node.args[position[name]] if len(node.args) > position[name] else None
                if arg is None:
                    codes.add("invalid_request" if name == "require" else None)
                elif isinstance(arg, ast.Constant):
                    codes.add(arg.value)
                else:
                    computed.add(ast.unparse(arg))
        codes.discard(None)
        self.assertGreater(len(codes), 50)
        # Codes built at run time: the code a caller passes to valid_text, and the reason of a pause.
        self.assertEqual(computed, {"code", "paused"})
        codes |= set(ledger.PAUSES) | {"manual", "local_dispatch_cap", "account_dispatch_cap", "accounts_paused"}
        self.assertEqual(sorted(code for code in codes if code not in server.HINTS), [])

    def test_a_report_before_receive_is_told_to_receive(self):
        import server
        self.call("/v1/jobs",self.job,key="early",status=201)
        proof = self.worker("reserve",{})
        early = {"id":proof["id"],"ticket":proof["ticket"],"outcome":"completed","output":"x"}
        refused = self.worker("report",early,status=409)["error"]
        self.assertEqual((refused["code"],refused["message"]),("not_received",server.HINTS["not_received"]))
        self.assertEqual(self.call("/v1/jobs/"+proof["id"])["state"],"offered")
        # A model reads the same refusal through MCP as a tool result that carries the next step.
        told = self.rpc("tools/call",{"name":"report","arguments":early})
        self.assertTrue(told["isError"])
        self.assertEqual(json.loads(told["content"][0]["text"])["error"]["message"],server.HINTS["not_received"])
        wrong = self.rpc("tools/call",{"name":"report","arguments":{**early,"outcome":"done"}})
        self.assertEqual((wrong["isError"],json.loads(wrong["content"][0]["text"])["error"]["message"]),
                         (True,server.HINTS["invalid_outcome"]))
        # Only a call that names no tool or breaks its schema is a protocol error.
        call = {"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"nope"}}
        unknown = self.call("/mcp",call,self.model,remote=True)["error"]
        self.assertEqual((unknown["code"],unknown["message"],unknown["data"]["message"]),
                         (-32602,"unknown_action",server.HINTS["unknown_action"]))
        self.worker("receive",{k:proof[k] for k in ("id","ticket")})
        self.assertEqual(self.worker("report",early)["state"],"completed")
        self.assertEqual(self.worker("report",{**early,"output":"y"},status=409)["error"]["code"],
                         "stale_or_conflicting_result")

    def test_a_wait_out_of_range_is_named(self):
        import server
        job = self.call("/v1/jobs",self.job,key="w",status=201)
        for query in ("?wait=26","?wait=100","?wait=x","?other=1","?wait=1&wait=2"):
            error = self.call("/v1/jobs/"+job["id"]+query,status=400)["error"]
            self.assertEqual((error["code"],error["message"]),("invalid_wait",server.HINTS["invalid_wait"]))
        self.assertEqual(self.call("/v1/jobs/"+job["id"]+"?wait=0")["id"],job["id"])

    def test_cli_to_mcp_and_stdio_back(self):
        env = {**host_os.environment(("OMATION_MEMORY_WRITER",)), "MUSEMATION_HOME":str(self.home),"MUSEMATION_PORT":str(self.owner.server_port),"LC_ALL":"C.UTF-8"}
        command = [sys.executable,"-B",str(Path(__file__).resolve().parents[1]/"client.py")]
        sent = subprocess.check_output(command+["submit",self.model,"검증","--key","first"],env=env)
        self.complete(self.model,"verified")
        reqs = [{"method":"initialize","params":{"protocolVersion":"2025-11-25"}},
                {"method":"tools/call","params":{"name":"musemation_get","arguments":{"id":json.loads(sent)["id"]}}}]
        data = "".join(json.dumps(dict(req,id=i,jsonrpc="2.0"))+"\n" for i,req in enumerate(reqs))
        replies = subprocess.check_output(command+["mcp"],input=data.encode(),env=env).splitlines()
        self.assertEqual(json.loads(json.loads(replies[1])["result"]["content"][0]["text"])["output"],
                         "verified")
        status = json.loads(subprocess.check_output(command+["status"],env=env))
        self.assertEqual(status["object"],self.model+".capabilities")
        closed = next(k for k in env if k.endswith("_PORT"))
        down = subprocess.run(command+["status"],env={**env,closed:"1"},capture_output=True)
        self.assertEqual((down.returncode,down.stdout),(1,b""))

    def test_gadget_pin_no_credential_or_replay(self):
        self.db.routes[self.model]="gadget"
        job = self.call("/v1/jobs",{**self.job,"model":self.model},key="first",status=201)
        self.worker("reserve",{},self.model,status=403)
        with patch("server.gadget.ask",return_value=("completed","안녕")) as mock:
            self.assertTrue(device_once(self.db,"/dummy"))
            self.assertFalse(device_once(self.db,"/dummy"))
            mock.assert_called_once()
            self.assertEqual(mock.call_args.args[1],job["id"])
            self.assertEqual(mock.call_args.args[-1],600)
            self.assertNotIn(self.auth[self.model],mock.call_args.args[2])
        self.assertEqual(self.call("/v1/jobs/"+job["id"])["output"],"안녕")

    def test_no_gadget_second_try_after_loss(self):
        self.db.routes[self.model]="gadget"
        job = self.call("/v1/jobs",{**self.job,"model":self.model},key="j",status=201)
        with patch("server.gadget.ask",side_effect=TimeoutError) as mock:
            device_once(self.db,"/dummy")
            self.assertFalse(device_once(self.db,"/dummy"))
            mock.assert_called_once()
        self.assertEqual(self.call("/v1/jobs/"+job["id"])["state"],"uncertain")
        self.call("/v1/jobs",{**self.job,"model":self.model},key="j2",status=409)

    def project(self, writable=True, name="project", commands=False):
        path = self.home/name
        path.mkdir()
        (path/"notes.txt").write_text("first", encoding="utf-8", newline="\n")
        self.db.workspace = Workspace(str(path), allow_write=writable, allow_exec=commands)
        self.addCleanup(self.db.workspace.close)
        return path

    def receive(self, access, key):
        """A worker job with this grant, received and running."""
        self.call("/v1/jobs",{**self.job,"role":"worker","workspace":access},key=key,status=201)
        offer = self.worker("reserve",{})
        proof = {k:offer[k] for k in ("id","ticket")}
        self.assertEqual(self.worker("receive",proof)["workspace"],access)
        return proof

    def running(self, proof, command="sleep 300"):
        """Start a command and return once the ledger has let it start: Workspace.run was called."""
        started, real = threading.Event(), Workspace.run
        def run(ws, *args, **options):
            started.set()
            return real(ws, *args, **options)
        patcher = mock.patch.object(Workspace, "run", run)
        patcher.start()
        self.addCleanup(patcher.stop)
        pool = cf.ThreadPoolExecutor(max_workers=1)
        self.addCleanup(pool.shutdown)
        pending = pool.submit(self.worker,"workspace_exec",{**proof,"command":command})
        self.assertTrue(started.wait(20))
        return pending

    def test_a_writer_edits_moves_and_deletes_and_a_reader_changes_nothing(self):
        import server
        folder = self.project()
        refused = self.call("/v1/jobs",{**self.job,"role":"worker","workspace":"exec"},key="no",status=403)
        self.assertEqual(refused["error"],server.error_body(403,"exec_denied")["error"])
        self.assertEqual(self.call("/v1/capabilities")["exec"]["enabled"],False)
        proof = self.receive("write","writer")
        names = {t["name"] for t in self.rpc("tools/list",{})["tools"]}
        self.assertLessEqual({"workspace_edit","workspace_mkdir","workspace_move","workspace_delete"},names)
        self.assertNotIn("workspace_exec",names)
        edited = self.tool("workspace_edit",{**proof,"path":"notes.txt","old_text":"first","new_text":"second"})
        self.assertEqual((edited["replacements"],(folder/"notes.txt").read_text(encoding="utf-8")),(1,"second"))
        self.worker("workspace_mkdir",{**proof,"path":"docs"})
        self.worker("workspace_move",{**proof,"path":"notes.txt","to":"docs/notes.txt"})
        missing = self.worker("workspace_delete",{**proof,"path":"docs/notes.txt"},status=422)["error"]
        self.assertEqual((missing["reason"],missing["message"]),("sha256_required",REASONS["sha256_required"]))
        self.worker("workspace_delete",{**proof,"path":"docs/notes.txt","expected_sha256":edited["sha256"]})
        self.worker("workspace_delete",{**proof,"path":"docs"})
        self.assertEqual(list(folder.iterdir()),[])
        # A server started without --allow-exec does not have the tool at all.
        self.worker("workspace_exec",{**proof,"command":"true"},status=404)
        self.worker("report",{**proof,"outcome":"completed","output":"ok"})
        (folder/"notes.txt").write_text("first", encoding="utf-8", newline="\n")
        reader = self.receive("read","reader")
        for action,args in (("edit",{"path":"notes.txt","old_text":"first","new_text":"x"}),
                            ("mkdir",{"path":"made"}),("move",{"path":"notes.txt","to":"other.txt"}),
                            ("delete",{"path":"notes.txt","expected_sha256":hashlib.sha256(b"first").hexdigest()})):
            denied = self.worker("workspace_"+action,{**reader,**args},status=403)["error"]
            self.assertEqual((denied["code"],denied["message"]),("write_denied",server.HINTS["write_denied"]))
        self.assertEqual([p.name for p in folder.iterdir()],["notes.txt"])
        self.assertEqual((folder/"notes.txt").read_text(encoding="utf-8"),"first")

    @unittest.skipUnless(confinement(),"needs macOS sandbox-exec, outside any other sandbox")
    def test_a_granted_worker_runs_commands_and_the_owner_reads_the_record(self):
        import server
        folder = self.project(commands=True)
        info = self.call("/v1/capabilities")
        self.assertEqual((info["workspace"],info["exec"]["enabled"],info["exec"]["network"]),("exec",True,"none"))
        for role in ("reviewer","researcher"):
            self.call("/v1/jobs",{**self.job,"role":role,"workspace":"exec"},key="bad",status=403)
        # A write grant is not an exec grant, on a server that allows both.
        writer = self.receive("write","writer")
        denied = self.worker("workspace_exec",{**writer,"command":"true"},status=403)["error"]
        self.assertEqual((denied["code"],denied["message"]),("exec_denied",server.HINTS["exec_denied"]))
        self.assertEqual(self.call("/v1/jobs/"+writer["id"]+"/runs")["data"],[])
        self.worker("report",{**writer,"outcome":"completed","output":"ok"})
        self.call("/v1/jobs",{**self.job,"role":"worker","workspace":"exec"},key="runner",status=201)
        offer = self.worker("reserve",{})
        proof = {k:offer[k] for k in ("id","ticket")}
        self.assertEqual(self.call("/v1/jobs/"+proof["id"])["workspace"],"exec")
        self.worker("workspace_exec",{**proof,"command":"true"},status=409)  # reserved, not received
        self.assertEqual(self.worker("receive",proof)["workspace"],"exec")
        self.assertIn("workspace_exec",[t["name"] for t in self.rpc("tools/list",{})["tools"]])
        done = self.tool("workspace_exec",{**proof,"command":"cat notes.txt; echo made > made.txt; exit 4"})
        self.assertEqual((done["outcome"],done["exit_code"],done["output"]),("exited",4,"first"))
        self.assertEqual((folder/"made.txt").read_text(encoding="utf-8"),"made\n")
        bad = self.worker("workspace_exec",{**proof,"command":" "},status=422)["error"]
        self.assertEqual((bad["reason"],bad["message"]),("invalid_command",REASONS["invalid_command"]))
        runs = self.call("/v1/jobs/"+proof["id"]+"/runs")["data"]
        self.assertEqual(len(runs),1)  # a refused request starts nothing and records nothing
        self.assertEqual({k:runs[0][k] for k in ("command","cwd","timeout_seconds","outcome","exit_code",
                                                  "output_bytes","output_sha256")},
                         {"command":"cat notes.txt; echo made > made.txt; exit 4","cwd":".","timeout_seconds":60,
                          "outcome":"exited","exit_code":4,"output_bytes":5,
                          "output_sha256":hashlib.sha256(b"first").hexdigest()})
        self.assertNotIn("output",runs[0])
        self.assertLessEqual(runs[0]["started_at"],runs[0]["ended_at"])
        self.call("/v1/jobs/"+"0"*8+"-0000-0000-0000-"+"0"*12+"/runs",status=404)
        # One job runs a bounded number of commands.
        raw = sqlite3.connect(self.db.path,isolation_level=None)
        self.addCleanup(raw.close)
        raw.executemany("INSERT INTO runs(job,started_at,command,cwd,timeout) VALUES(?,1,'true','.',1)",
                        [(proof["id"],)]*(ledger.MAX_RUNS-1))
        # The record is read 50 at a time, so a full one never outgrows a read.
        seen, after, more = 0, 0, True
        while more:
            page = self.call(f"/v1/jobs/{proof['id']}/runs?after={after}")
            self.assertLessEqual(len(page["data"]),50)
            seen, after, more = seen + len(page["data"]), page["next_after"], page["more"]
        self.assertEqual(seen,ledger.MAX_RUNS)
        for bad in ("?after=x","?other=1","?after=1&after=2"):
            self.assertEqual(self.call(f"/v1/jobs/{proof['id']}/runs{bad}",status=400)["error"]["code"],"invalid_after")
        limit = self.worker("workspace_exec",{**proof,"command":"true"},status=429)["error"]
        self.assertEqual((limit["code"],limit["message"]),("exec_limit",server.HINTS["exec_limit"]))
        self.worker("report",{**proof,"outcome":"completed","output":"ok"})
        self.worker("workspace_exec",{**proof,"command":"true"},status=409)

    @unittest.skipUnless(confinement(),"needs macOS sandbox-exec, outside any other sandbox")
    def test_cancel_pause_and_report_each_end_a_running_command(self):
        self.project(commands=True)
        resume = lambda: self.call("/v1/quota/"+self.model+"/resume",{})
        for way in ("cancel","pause","report"):
            with self.subTest(way=way):
                proof = self.receive("exec","stop-"+way)
                pending = self.running(proof)
                if way == "cancel":
                    busy = self.worker("workspace_exec",{**proof,"command":"true"},status=409)["error"]
                    self.assertEqual(busy["code"],"exec_busy")
                    self.call("/v1/jobs/"+proof["id"]+"/cancel",{})
                elif way == "pause":
                    self.call("/v1/quota/"+self.model+"/pause",{})
                else:
                    self.worker("report",{**proof,"outcome":"failed"})
                self.assertEqual(pending.result(timeout=30)["outcome"],"stopped")
                run = self.call("/v1/jobs/"+proof["id"]+"/runs")["data"][-1]
                self.assertEqual((run["outcome"],run["exit_code"]),("stopped",None))
                if way == "pause":
                    self.worker("report",{**proof,"outcome":"failed"})
                resume()

    @unittest.skipUnless(confinement(),"needs macOS sandbox-exec, outside any other sandbox")
    def test_a_stop_or_an_error_around_the_start_is_recorded_as_it_happened(self):
        self.project(commands=True)
        proof = self.receive("exec","edges")
        real = self.db.workspace.plan
        def plan(args, budget):
            self.db.stop.set()  # the server begins to stop while the run is being recorded
            return real(args, budget)
        with mock.patch.object(self.db.workspace,"plan",plan):
            self.assertEqual(self.worker("workspace_exec",{**proof,"command":"true"},status=503)["error"]["code"],
                             "server_stopping")
        self.db.stop.clear()
        # A guard that fails after the command started: the record says it was stopped, not that it never ran.
        with mock.patch.object(self.db,"_may_run",side_effect=[True, sqlite3.OperationalError("disk")]):
            self.worker("workspace_exec",{**proof,"command":"sleep 300"},status=500)
        self.assertEqual([r["outcome"] for r in self.call("/v1/jobs/"+proof["id"]+"/runs")["data"]],
                         ["not_started","stopped"])

    @unittest.skipUnless(confinement(),"needs macOS sandbox-exec, outside any other sandbox")
    def test_a_job_that_ended_after_the_check_starts_no_command(self):
        self.project(commands=True)
        proof = self.receive("exec","late")
        # The job ends between the granting transaction and the start: no process is started.
        with mock.patch.object(self.db,"_may_run",return_value=False), \
                mock.patch.object(Workspace,"run",side_effect=AssertionError("started")):
            refused = self.worker("workspace_exec",{**proof,"command":"true"},status=409)["error"]
        self.assertEqual(refused["code"],"not_running")
        run = self.call("/v1/jobs/"+proof["id"]+"/runs")["data"]
        self.assertEqual([(r["outcome"],r["exit_code"]) for r in run],[("not_started",None)])
        self.assertIsNotNone(run[0]["ended_at"])

    @unittest.skipUnless(confinement(),"needs macOS sandbox-exec, outside any other sandbox")
    def test_a_stopping_server_ends_its_command_before_it_goes_on(self):
        self.project(commands=True)
        proof = self.receive("exec","halting")
        pending = self.running(proof)
        self.db.halt()
        # halt() returned, so the command is gone and its end is on record.
        self.assertEqual(self.db.runs(proof["id"])["data"][-1]["outcome"],"stopped")
        self.assertEqual(pending.result(timeout=30)["outcome"],"stopped")
        late = self.worker("workspace_exec",{**proof,"command":"true"},status=503)["error"]
        self.assertEqual(late["code"],"server_stopping")
        self.assertEqual(len(self.db.runs(proof["id"])["data"]),1)

    def ticket(self, access, role="worker"):
        self.call("/v1/jobs", {**self.job,"workspace":access,"role":role},key="project-job",status=201)
        reserve = self.worker("reserve",{})
        return {k:reserve[k] for k in ("id","ticket")}

    def test_no_cross_product_and_fail_closed_workspace(self):
        self.call("/v1/jobs",{**self.job,"model":"foreign"},key="bad",status=400)
        self.call("/v1/jobs",{**self.job,"fallback":"other"},key="bad",status=400)
        self.call("/v1/jobs",{**self.job,"workspace":"read"},key="bad",status=403)
        self.call("/v1/chat/completions",{**self.chat,"model":"foreign"},key="bad",status=400)
        self.call("/v1/chat/completions",{**self.chat,"workspace":"write"},key="bad",status=400)
        self.project(writable=False)
        self.call("/v1/jobs",{**self.job,"role":"worker","workspace":"write"},key="bad",status=403)
        self.assertFalse(self.worker("reserve",{})["available"])
        self.assertNotIn("workspace_write",[t["name"] for t in self.rpc("tools/list",{})["tools"]])

    def test_read_only_role_and_cancel_fence(self):
        folder = self.project()
        for role in ("reviewer","researcher"):
            self.call("/v1/jobs",{**self.job,"role":role,"workspace":"write"},key="bad",status=403)
        proof = self.ticket("read","reviewer")
        request = {**proof,"path":"notes.txt"}
        self.worker("workspace_read",request,status=409)
        self.assertEqual(self.tool("receive",proof)["workspace"],"read")
        self.assertEqual(self.tool("workspace_read",request)["content"],"first")
        self.worker("workspace_write",{**request,"content":"no","create":True},status=403)
        self.worker("workspace_read",{**request,"ticket":"guess"},status=409)
        refused = self.worker("workspace_read",{**request,"path":"../owner.key"},status=422)["error"]
        self.assertEqual((refused["code"],refused["reason"],refused["message"]),
                         ("workspace_rejected","path_denied",REASONS["path_denied"]))
        told = self.rpc("tools/call",{"name":"workspace_read","arguments":{**request,"path":"../owner.key"}})
        self.assertEqual((told["isError"],json.loads(told["content"][0]["text"])["error"]["reason"]),
                         (True,"path_denied"))
        self.call("/v1/jobs/"+proof["id"]+"/cancel",{})
        self.worker("workspace_read",request,status=409)
        self.assertEqual((folder/"notes.txt").read_text(encoding="utf-8"),"first")

    def test_writer_scoped_updates_and_replay(self):
        folder = self.project()
        proof = self.ticket("write")
        self.assertEqual(self.worker("receive",proof)["workspace"],"write")
        task = {**proof,"path":"notes.txt"}
        sha = self.worker("workspace_read", task)["sha256"]
        self.assertEqual(sha,hashlib.sha256(b"first").hexdigest())
        self.call("/v1/quota/"+self.model+"/pause",{})
        self.worker("workspace_read",task,status=409)
        self.call("/v1/quota/"+self.model+"/resume",{})
        change = {**task,"content":"update","expected_sha256":sha}
        self.tool("workspace_write", change)
        self.worker("workspace_write",change,status=422)
        self.assertEqual((folder/"notes.txt").read_text(encoding="utf-8"),"update")
        self.worker("report",{**proof,"outcome":"completed","output":"ok"})
        self.worker("workspace_read",task,status=409)

    def test_workspace_grant_cannot_be_upgraded(self):
        self.project()
        proof = self.ticket("none")
        self.call("/v1/jobs",{**self.job,"role":"worker","workspace":"read"},
                  key="project-job",status=409)
        self.worker("receive",proof)
        self.worker("workspace_read",{**proof,"path":"notes.txt"},status=403)

    def test_restart_with_different_root_is_fenced(self):
        self.project()
        proof = self.ticket("read")
        self.worker("receive",proof)
        self.project(name="other")
        self.worker("workspace_read",{**proof,"path":"notes.txt"},status=409)


@unittest.skipUnless(confinement(), "needs macOS sandbox-exec, outside any other sandbox")
class HangupTests(unittest.TestCase):
    def test_closing_the_terminal_ends_the_command_before_the_server(self):
        import os, select, signal, socket
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        home, project = root / "home", root / "project"
        project.mkdir()
        model = ledger.MODELS[0]
        env = {**host_os.environment(("OMATION_MEMORY_WRITER",)), "HOME": str(root), model.upper() + "_HOME": str(home), "LC_ALL": "C.UTF-8", "PATH": os.environ["PATH"]}
        command = [sys.executable, "-B", str(Path(__file__).resolve().parents[1] / "server.py")]
        subprocess.run(command + ["init"], env=env, check=True, capture_output=True, timeout=20)
        if model == "duetomation":
            Ledger(home / "jobs.sqlite3").set_plan_consent(True)
        with socket.socket() as a, socket.socket() as b:
            a.bind(("127.0.0.1", 0))
            b.bind(("127.0.0.1", 0))
            owner_port, worker_port = a.getsockname()[1], b.getsockname()[1]
        proc = subprocess.Popen(command + ["serve", "--port", str(owner_port), "--worker-port", str(worker_port),
                                           "--workspace", str(project), "--allow-write", "--allow-exec"],
                                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.stderr.close)
        self.assertTrue(select.select([proc.stdout], [], [], 20)[0])
        proc.stdout.readline()
        keys = {name: (home / (name + ".key")).read_text(encoding="utf-8").strip() for name in ("owner", model)}

        def call(port, key, path, data, idem=None):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
            try:
                headers = {"Authorization": "Bearer " + keys[key], "Content-Type": "application/json"}
                headers.update({"Idempotency-Key": idem} if idem else {})
                conn.request("POST", path, json.dumps(data).encode(), headers)
                return json.loads(conn.getresponse().read())
            finally:
                conn.close()

        call(owner_port, "owner", "/v1/jobs", {"model": model, "prompt": "x", "workspace": "exec"}, "hangup")
        offer = call(worker_port, model, "/work/reserve", {})
        proof = {k: offer[k] for k in ("id", "ticket")}
        call(worker_port, model, "/work/receive", proof)
        fifo = project / "ready.fifo"
        os.mkfifo(fifo)
        def release():  # a reader still waiting to open the pipe is let go
            try:
                os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
            except OSError:
                pass
        self.addCleanup(release)
        pool = cf.ThreadPoolExecutor(max_workers=2)
        self.addCleanup(pool.shutdown)
        ready = pool.submit(lambda: fifo.read_text(encoding="utf-8"))
        pending = pool.submit(call, worker_port, model, "/work/workspace_exec",
                              {**proof, "command": "sleep 300 & echo $! > ready.fifo; wait"})
        child = int(ready.result(timeout=20))
        proc.send_signal(signal.SIGHUP)
        self.assertEqual(proc.wait(timeout=60), 0)
        cf.wait([pending], timeout=30)
        queue = select.kqueue()
        self.addCleanup(queue.close)
        try:
            queue.control([select.kevent(child, select.KQ_FILTER_PROC, select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                                         select.KQ_NOTE_EXIT)], 0)
        except ProcessLookupError:
            pass  # already gone
        else:
            self.assertEqual(len(queue.control(None, 1, 20)), 1)
        db = sqlite3.connect(home / "jobs.sqlite3")
        self.addCleanup(db.close)
        self.assertEqual(db.execute("SELECT outcome FROM runs").fetchall(), [("stopped",)])
