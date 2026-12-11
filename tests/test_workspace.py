"""Offline tests for scoped local work. All file mutations stay inside temporary directories."""
import ast
from concurrent.futures import ThreadPoolExecutor
import errno
import hashlib
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

import workspace
from workspace import REASONS, TOOLS, Workspace, MAX_FILE


class WorkspaceTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.temp = Path(tmp.name).resolve()
        self.root = self.temp / "repo"
        self.root.mkdir()
        self.src = self.root / "src"
        self.src.mkdir()
        self.file = self.src / "main.py"
        self.file.write_text("안녕하세요\nprint(45)\n", encoding="utf-8")
        self.outside = self.temp / "outside.md"
        self.outside.write_text("outside")
        self.ro = Workspace(str(self.root))
        self.rw = Workspace(str(self.root), allow_write=True)

    def create(self, path, text="preview"):
        return self.rw.call("workspace_write", {"path": path, "create": True, "content": text})

    def read(self, path="src/main.py"):
        return self.ro.call("workspace_read", {"path": path})

    def replace(self, digest, text, path="src/main.py"):
        return self.rw.call("workspace_write", {
            "path": path, "content": text, "expected_sha256": digest})

    def test_tools_and_validation(self):
        self.assertEqual({item["name"] for item in TOOLS},
                         {"workspace_list", "workspace_search", "workspace_read", "workspace_write"})
        for action, args in (
            ("workspace_exec", {}), ("workspace_read", {}), ("workspace_list", []),
            ("workspace_read", {"path": "src/main.py", "root": "/tmp"}),
            ("workspace_list", {"path": 12}), ("workspace_search", {"query": []}),
            ("workspace_search", {"query": "\t"}), ("workspace_search", {"query": "\na"}),
            ("workspace_search", {"query": "x"*257}), ("workspace_list", {"path": "\ud800"}),
        ):
            with self.subTest(action=action, args=args), self.assertRaises(ValueError):
                self.ro.call(action, args)
        with self.assertRaisesRegex(ValueError, "^read_only$"):
            self.ro.call("workspace_write", {"path":"x.txt", "create":True, "content":"w"})
        self.assertFalse((self.root / "x.txt").exists())

    def test_every_refusal_has_a_reason_text(self):
        # Read from the syntax tree: the word of each _require and ValueError call.
        codes, computed = {"invalid_workspace_request"}, set()
        for node in ast.walk(ast.parse(Path(workspace.__file__).read_text())):
            name = isinstance(node, ast.Call) and getattr(node.func, "id", None)
            if name not in ("_require", "ValueError"):
                continue
            index = 1 if name == "_require" else 0
            if len(node.args) > index:
                arg = node.args[index]
                (codes if isinstance(arg, ast.Constant) else computed).add(
                    arg.value if isinstance(arg, ast.Constant) else ast.unparse(arg))
        self.assertGreater(len(codes), 15)
        self.assertEqual(computed, {"code"})  # the word _require was given
        self.assertEqual(sorted(code for code in codes if code not in REASONS), [])

    def test_search_list_and_utf8(self):
        obj = self.read()
        self.assertEqual(obj["content"].encode(), self.file.read_bytes())
        self.assertEqual(obj["bytes"], len(self.file.read_bytes()))
        self.assertEqual(obj["sha256"], hashlib.sha256(self.file.read_bytes()).hexdigest())
        self.assertEqual(self.ro.call("workspace_list", {})["entries"],
                         [{"path":"src", "type":"directory"}])
        self.assertEqual(self.ro.call("workspace_list", {"path":"src"})["entries"][0]["path"],
                         "src/main.py")
        result = self.ro.call("workspace_search", {"query":"print("})
        self.assertFalse(result["truncated"])
        self.assertEqual(result["matches"], [{"path":"src/main.py", "line":2, "snippet":"print(45)"}])
        self.assertEqual(self.ro.call("workspace_search", {"query":".*"})["matches"], [])

    def test_path_safety(self):
        paths = ("", ".", "../outside.md", "src/../outside.md", "/tmp/a.txt", "./main.py",
                 "src//main.py", "src/./main.py", "x\\escape.md", "-flag.txt", "a\0.txt",
                 "a\n.txt", "a;.py", "a\u202e.txt", ".env", ".git/config", ".hidden/foo.txt",
                 "auth.json", "app.PEM.txt", "API-Key.md", "config.json", "api_token.yml",
                 "id_rsa.txt", "a.exe", "node_modules/abc/a.js", "a"*170 + ".py",
                 "src/"*17 + "a.md", "unknown", "pkg/\uff0eenv.txt", "file.\uff54xt")
        for path in paths:
            with self.subTest(path=path):
                for op in (self.read, self.create):
                    with self.assertRaises(ValueError):
                        op(path)
        self.assertEqual(self.outside.read_text(), "outside")

    def test_new_file_and_optimistic_replace(self):
        path = "src/설명.md"
        created = self.create(path, "한글")
        self.assertTrue(created["created"])
        self.assertEqual(created["bytes"], 6)
        with self.assertRaisesRegex(ValueError, "^already_exists$"):
            self.create(path, "lost")
        changed = self.replace(created["sha256"], "updated", path)
        self.assertFalse(changed["created"])
        with self.assertRaisesRegex(ValueError, "^stale_revision$"):
            self.replace(created["sha256"], "stale", path)
        self.assertEqual(self.read(path)["content"], "updated")
        self.assertEqual(self.read(path)["sha256"], changed["sha256"])
        self.assertFalse(list(self.src.glob(".work-*")))

    def test_no_implicit_overwrite_or_execute(self):
        old = self.read()
        for kwargs in ({}, {"create":False}, {"create":1}, {"expected_sha256":"invalid"},
                       {"expected_sha256":old["sha256"], "create":True}):
            with self.assertRaises(ValueError):
                self.rw.call("workspace_write", {"path":"src/main.py", "content":"changed", **kwargs})
        for mode in (0o700, 0o400):
            self.file.chmod(mode)
            with self.assertRaisesRegex(ValueError, "^write_denied$"):
                self.replace(old["sha256"], "changed")
        self.assertEqual(self.read(), old)

    def test_sensitive_and_malformed_text(self):
        for value in ("\0unsafe", "\u202ebidi", "GITHUB_TOKEN = 'sample'", "password: hidden",
                      "AWS_SECRET_ACCESS_KEY=example", "https://user:pass@example.test",
                      "-----BEGIN RSA PRIVATE KEY-----", "Bearer opaque-key", "x"*(MAX_FILE+1)):
            self.file.write_text(value, encoding="utf-8")
            with self.subTest(prefix=value[:4]):
                with self.assertRaises(ValueError):
                    self.read()
                with self.assertRaises(ValueError):
                    self.create("leak.txt", value)
        self.file.write_bytes(b"\xfe\xff")
        with self.assertRaisesRegex(ValueError, "^invalid_utf8$"):
            self.read()
        self.assertFalse((self.root/"leak.txt").exists())
        self.create("limit.txt", "x" * MAX_FILE)
        self.assertEqual(self.read("limit.txt")["bytes"], MAX_FILE)

    def test_special_files_and_links_are_never_followed(self):
        (self.root/"link").symlink_to(self.temp, target_is_directory=True)
        (self.root/"victim.md").symlink_to(self.outside)
        os.link(self.outside, self.root/"hard.md")
        os.mkfifo(self.root/"pipe.txt")
        for path in ("link/outside.md", "victim.md", "hard.md", "pipe.txt"):
            for op in (self.read, self.create):
                with self.assertRaises(ValueError):
                    op(path)
            with self.assertRaises(ValueError):
                self.replace(hashlib.sha256(b"outside").hexdigest(), "changed", path)
        self.assertFalse(self.ro.call("workspace_search", {"query":"outside"})["matches"])
        self.assertEqual(self.outside.read_text(), "outside")
        self.assertEqual(self.ro.call("workspace_list", {})["entries"],
                         [{"path":"src","type":"directory"}])

    def test_root_replacement_fails_closed(self):
        bad = self.temp/"elsewhere"
        bad.symlink_to(self.root, target_is_directory=True)
        for path in ("/", "..", "./folder", "/proc", "/tmp", str(bad), str(bad/"src")):
            with self.assertRaises(ValueError):
                Workspace(path)
        self.root.rename(self.temp/"old")
        self.root.mkdir()
        with self.assertRaisesRegex(ValueError, "^workspace_changed$"):
            self.create("new.txt")

    def test_concurrent_revision_has_one_winner(self):
        digest = self.read()["sha256"]
        def attempt(n):
            try:
                return self.replace(digest, str(n))["sha256"]
            except ValueError as exc:
                self.assertEqual(str(exc), "stale_revision")
                return None
        with ThreadPoolExecutor(max_workers=8) as pool:
            winners = list(filter(None,pool.map(attempt, range(16))))
        self.assertEqual(winners, [self.read()["sha256"]])

    def test_io_failure_before_or_after_publish(self):
        old = self.read()
        with mock.patch("workspace.os.fsync", side_effect=OSError(errno.EIO,"disk")):
            with self.assertRaisesRegex(ValueError, "^workspace_unavailable$"):
                self.replace(old["sha256"],"incomplete")
        self.assertEqual(old, self.read())
        with mock.patch("workspace.os.fsync", side_effect=[None,OSError(errno.EIO,"disk")]):
            with self.assertRaisesRegex(ValueError, "^commit_unconfirmed$"):
                self.replace(old["sha256"],"check this")
        self.assertEqual(self.read()["content"],"check this")
        self.assertFalse(list(self.src.glob(".work-*")))

    def test_bounded_recursion(self):
        self.file.write_text("needle\n"*100)
        (self.src/"hide.txt").write_text("needle\nsecret = 'never'\n")
        (self.src/".hidden.py").write_text("needle\n")
        result = self.ro.call("workspace_search", {"query":"needle","path":"src"})
        self.assertTrue(result["truncated"])
        self.assertEqual(len(result["matches"]),32)
        self.assertTrue(all(x["path"]=="src/main.py" for x in result["matches"]))
