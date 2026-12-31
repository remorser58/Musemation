"""Offline first-run behavior with temporary private homes and loopback listeners."""
import json
from pathlib import Path
import socket
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest

import connect
import host_os
import host_support as support
import server


MODEL = connect.MODEL
ENV = connect.ENV
ROOT = Path(__file__).resolve().parents[1]
CMD = [sys.executable, "-B", str(ROOT / "connect.py")]


class ConnectionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name).resolve()
        self.state = self.folder / "local state"
        self.env = {**host_os.environment(("OMATION_MEMORY_WRITER",)), "HOME":str(self.folder),
                    "USERPROFILE":str(self.folder), ENV+"_HOME":str(self.state), "LC_ALL":"C.UTF-8"}

    def launch(self, *args, success=True):
        r = subprocess.run(CMD + list(args), cwd=self.folder, stdin=subprocess.DEVNULL,
                           env=self.env, capture_output=True, timeout=8)
        self.assertEqual(r.returncode == 0, success, r.stderr)
        return (r.stdout + r.stderr).decode()

    def test_prepare_reuses_private_keys_and_exports_only_nonsecret_fragments(self):
        self.env[ENV+"_OWNER_KEY"] = "x"*43
        opts = ["--prepare","--port","23456","--worker-port","23457","--host","jobs.Example.org"]
        out = self.launch(*opts)
        stored = server.keys(self.state)
        out += self.launch(*opts)
        self.assertEqual(stored, server.keys(self.state))
        self.assertIn(connect.ACCOUNT, out)
        self.assertIn("https://jobs.example.org/mcp", out)
        self.assertNotIn("owner.key", out)
        self.assertIn(MODEL+".key", out)
        omp = self.state / "omp.json"
        spec = self.state / "connector.openapi.json"
        for f in (omp, spec):
            support.assert_private(self, f)
        meta = json.loads(omp.read_text(encoding="utf-8"))["mcpServers"][MODEL]
        self.assertEqual(meta["env"], {ENV+"_HOME":str(self.state), ENV+"_PORT":"23456"})
        self.assertEqual(json.loads(spec.read_text(encoding="utf-8"))["servers"], [{"url":"https://jobs.example.org"}])
        for secret in (*stored.values(), self.env[ENV+"_OWNER_KEY"]):
            self.assertNotIn(secret, out + omp.read_text(encoding="utf-8") + spec.read_text(encoding="utf-8"))
        self.assertEqual(list(self.folder.iterdir()), [self.state])

    def test_preserve_host_until_an_explicit_change(self):
        self.launch("--prepare", "--host", "one.example.org")
        spec = self.state / "connector.openapi.json"
        before = spec.read_bytes(), spec.stat().st_ino
        out = self.launch("--prepare", "--port", "4021")
        self.assertIn("기존 커넥터 명세를 보존", out)
        self.assertIn("적용하지 않습니다", out)
        self.assertNotIn("원격 MCP", out)
        self.assertEqual(before, (spec.read_bytes(), spec.stat().st_ino))
        self.launch("--prepare", "--port", "4022", "--host", "two.example.org")
        self.assertEqual(json.loads(spec.read_bytes())["servers"], [{"url":"https://two.example.org"}])
        omp = json.loads((self.state / "omp.json").read_bytes())
        self.assertEqual(omp["mcpServers"][MODEL]["env"][ENV+"_PORT"], "4022")

    def test_customizations_block_both_replacements(self):
        self.launch("--prepare", "--host", "first.example.org")
        omp, spec = self.state / "omp.json", self.state / "connector.openapi.json"
        for path in (omp, spec):
            original = path.read_bytes()
            content = json.loads(original)
            if path == omp:
                content["mcpServers"][MODEL]["env"]["OTHER"] = "local-only"
            else:
                content["info"]["description"] = "local-only"
            path.write_text(json.dumps(content), encoding="utf-8")
            before = [f.read_bytes() for f in (omp, spec)]
            out = self.launch("--prepare", "--host", "second.example.org", "--port", "4023", success=False)
            self.assertIn(path.name, out)
            self.assertNotIn("local-only", out)
            self.assertEqual(before, [f.read_bytes() for f in (omp, spec)])
            path.write_bytes(original)

    def test_invalid_saved_spec_blocks_prepare_without_host(self):
        self.launch("--prepare")
        spec = self.state / "connector.openapi.json"
        spec.write_text('{"servers":[]}', encoding="utf-8")
        self.launch("--prepare", success=False)
        self.assertEqual(spec.read_text(encoding="utf-8"), '{"servers":[]}')

    def test_check_and_invalid_arguments_do_not_initialize(self):
        for cmd in (["--check"], ["--open", "--prepare"], ["--host", "x..y"],
                    ["--host", "http://example.org"], ["--host", "127.0.0.1"],
                    ["--port","4567","--worker-port","4567"], ["--muse-gadget","local"]):
            self.launch(*cmd, success=False)
            self.assertFalse(self.state.exists())

    def test_partial_state_and_symlink_refused(self):
        self.launch("--prepare")
        target = self.folder / "external"
        target.write_text("preserve", encoding="utf-8")
        file = self.state / "omp.json"
        original = file.read_bytes()
        file.unlink()
        file.symlink_to(target)
        self.launch("--prepare", success=False)
        self.assertEqual(target.read_text(encoding="utf-8"), "preserve")
        file.unlink()
        file.write_bytes(original)
        file.chmod(0o600)
        worker = self.state / (MODEL+".key")
        worker.unlink()
        self.launch("--prepare", success=False)
        self.assertFalse(worker.exists())

    def test_no_automatic_resume(self):
        self.launch("--prepare")
        db = server.Ledger(self.state / "jobs.sqlite3")
        task, fresh = db.submit("test", {"model":MODEL, "prompt":"synthetic"})
        self.assertTrue(fresh)
        self.assertIn("미완료", self.launch("--host", "local.example.net", success=False))
        self.assertEqual(db.get(task["id"])["state"], "queued")

    def test_foreground_and_read_only_probe(self):
        self.env.pop(ENV+"_HOME")
        self.state = self.folder / ("." + MODEL)
        with socket.socket() as left, socket.socket() as right:
            left.bind(("127.0.0.1",0))
            right.bind(("127.0.0.1",0))
            port, worker = left.getsockname()[1], right.getsockname()[1]
        self.env.update({ENV+"_PORT":str(port), ENV+"_WORKER_PORT":str(worker)})
        p = subprocess.Popen(CMD, cwd=self.folder, env=self.env, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0)
        try:
            for _ in range(200):
                if p.poll() is not None:
                    break
                try:
                    with socket.create_connection(("127.0.0.1",port), timeout=.1):
                        break
                except OSError:
                    time.sleep(.02)
            self.assertIsNone(p.poll())
            def snapshot():
                # Windows locks byte zero beyond the end of an empty lock file. Don't read past EOF.
                return {f.name: f.read_bytes() if f.stat().st_size else b"" for f in self.state.iterdir()}

            before = snapshot()
            out = self.launch("--check")
            self.assertEqual(before, snapshot())
            self.assertIn("로컬 API 응답 확인 (connector)", out)
            self.assertEqual(out.count("기록 없음"), 2)
        finally:
            if p.poll() is None:
                p.send_signal(signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGTERM)
            stdout, stderr = p.communicate(timeout=6)
        self.assertEqual(p.returncode, 0, stderr)
        self.assertIn(f"127.0.0.1:{worker}".encode(), stdout)
        for secret in server.keys(self.state).values():
            self.assertNotIn(secret.encode(), stdout + stderr + out.encode())

    def test_time_validation(self):
        self.assertEqual(connect.seen(1), "1970-01-01T00:00:01+00:00")
        for value in (True, -1, "1"):
            with self.assertRaises(ValueError):
                connect.seen(value)

    @unittest.skipUnless(sys.platform.startswith("linux"),"Linux gadget only")
    def test_prepare_never_invokes_device(self):
        binary = self.folder / "musegadget"
        binary.write_text("#!/bin/sh\ntouch invoked\n", encoding="utf-8", newline="\n")
        binary.chmod(0o700)
        out = self.launch("--prepare", "--muse-gadget", str(binary))
        self.assertIn("페어링", out)
        self.assertNotIn(MODEL+".key", out)
        self.assertFalse((self.folder / "invoked").exists())
        self.launch("--prepare","--muse-gadget",str(binary),"--host","test.example.net",success=False)
