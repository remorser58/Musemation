import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest

import host_os
import config
import host_support as support
import server

ROOT = Path(__file__).resolve().parents[1]


def free_ports():
    with socket.socket() as left, socket.socket() as right:
        left.bind(("127.0.0.1",0))
        right.bind(("127.0.0.1",0))
        return left.getsockname()[1],right.getsockname()[1]


class SetupTests(unittest.TestCase):
    def test_generated_configs(self):
        spec = config.connector("connector.example.com")
        self.assertEqual(json.loads((ROOT/"connector.openapi.json").read_text(encoding="utf-8")),spec)
        self.assertEqual(set(spec["paths"]),{"/work/reserve","/work/receive","/work/report"})
        self.assertNotIn("/v1/",json.dumps(spec))
        self.assertEqual(spec["components"]["securitySchemes"]["worker_key"]["scheme"],"bearer")
        for host in ("https://host","tools.example/owner", "user@tools.example", "server:8089"):
            with self.assertRaises(ValueError):
                config.connector(host)
        readonly = config.connector("host.example.test", "read")
        self.assertNotIn("/work/workspace_write", readonly["paths"])
        both = config.connector("host.example.test", "write")
        for action in ("workspace_search","workspace_list","workspace_read","workspace_write"):
            spec = both["paths"]["/work/"+action]["post"]["requestBody"]["content"]["application/json"]["schema"]
            self.assertTrue({"ticket","id"}.issubset(spec["required"]))
        settings = config.omp()["mcpServers"]["musemation"]
        self.assertNotIn("MUSEMATION_OWNER_KEY",settings["env"])
        self.assertEqual(Path(settings["args"][1]),ROOT/"client.py")

    def test_key_file_and_credential_separation(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            auth = server.keys(home,True)
            self.assertEqual(len(set(auth.values())),2)
            self.assertEqual(server.keys(home,True),auth)
            with server.instance(home):
                with self.assertRaises(SystemExit):
                    with server.instance(home):
                        pass
            key = home/"owner.key"
            support.expose(key)
            with self.assertRaises(SystemExit):
                server.keys(home)
            support.close_off(key)
            key.write_text(auth["musemation"], encoding="utf-8")
            with self.assertRaises(SystemExit):
                server.keys(home)

    def test_foreground_server_with_real_cli_and_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            port,worker = free_ports()
            env = {**host_os.environment(("OMATION_MEMORY_WRITER",)), "MUSEMATION_HOME":tmp,"MUSEMATION_PORT":str(port),"LC_ALL":"C.UTF-8"}
            cmd = [sys.executable,"-B",str(ROOT/"server.py")]
            cli = [sys.executable,"-B",str(ROOT/"client.py")]
            subprocess.check_output(cmd+["init"],env=env)
            def launch_once():
                p = subprocess.Popen(cmd+["serve","--worker-port",str(worker)],env=env,
                                     stdout=subprocess.PIPE,stderr=subprocess.PIPE)
                try:
                    for _ in range(100):
                        try:
                            with socket.create_connection(("127.0.0.1",port),.1):
                                break
                        except OSError:
                            time.sleep(.02)
                    self.assertIsNone(p.poll())
                    raw = subprocess.check_output(cli+["submit","musemation","작업","--key","a"],env=env)
                    job = json.loads(raw)
                    self.assertEqual(job["state"],"queued")
                    return job["id"]
                finally:
                    p.terminate()
                    stdout,stderr=p.communicate(timeout=4)
                    self.assertEqual(stderr,b"")
                    for name in server.KEYS:
                        self.assertNotIn((Path(tmp)/(name+".key")).read_bytes().strip(),stdout)
            self.assertEqual(launch_once(),launch_once())
            (Path(tmp)/"jobs.sqlite3").unlink()
            result = subprocess.run(cmd+["init"],env=env,capture_output=True)
            self.assertNotEqual(result.returncode,0)
            self.assertFalse((Path(tmp)/"jobs.sqlite3").exists())
