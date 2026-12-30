"""Offline tests for scoped local work. All file mutations stay inside temporary directories."""
import ast
from concurrent.futures import ThreadPoolExecutor
import errno
import hashlib
import os
from pathlib import Path
import re
import select
import socket
from tempfile import TemporaryDirectory
import time
from unittest import TestCase, mock, skipUnless

import host_support as support
import workspace
from workspace import REASONS, TOOLS, Workspace, MAX_FILE, MAX_LARGE, OUTPUT_HEAD, OUTPUT_TAIL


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
        self.file.write_text("안녕하세요\nprint(45)\n", encoding="utf-8", newline="\n")
        self.outside = self.temp / "outside.md"
        self.outside.write_text("outside", encoding="utf-8", newline="\n")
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
        self.assertEqual({item["name"] for item in TOOLS}, {"workspace_" + name for name in (
            "list", "search", "read", "write", "edit", "mkdir", "move", "delete", "exec")})
        # Every tool that changes something needs more than a read grant, and only exec runs commands.
        self.assertEqual({name for name in workspace.LEVEL if workspace.allows("write", name)},
                         {"workspace_" + name for name in ("write", "edit", "mkdir", "move", "delete")})
        self.assertEqual([name for name in workspace.LEVEL if not workspace.allows("write", name)],
                         ["workspace_exec"])
        self.assertFalse(any(workspace.allows("read", name) for name in workspace.LEVEL))
        with self.assertRaises(ValueError):
            Workspace(str(self.root), allow_exec=True)  # a command can write, so exec needs write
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
        for node in ast.walk(ast.parse(Path(workspace.__file__).read_text(encoding="utf-8"))):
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
        self.assertEqual(self.outside.read_text(encoding="utf-8"), "outside")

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
        for mode in ((0o400,) if os.name == "nt" else (0o700, 0o400)):
            self.file.chmod(mode)
            with self.assertRaisesRegex(ValueError, "^write_denied$"):
                self.replace(old["sha256"], "changed")
        self.assertEqual(self.read(), old)

    def test_the_content_check_takes_time_in_step_with_the_text(self):
        # A file of 1 MiB is checked under the ledger's lock. Before, 64 KiB of "-eyJ" took about 4 s.
        for unit in ("-eyJ", "-a", "://a:b", "-x-api-ke", "-eyJaaaaaa.", "pwd   ", "-sk-a"):
            text = (unit * (MAX_LARGE // len(unit) + 1))[:MAX_LARGE]
            began = time.monotonic()
            workspace._SENSITIVE.search(text)
            workspace._plain(text)
            self.assertLess(time.monotonic() - began, 5, unit)

    def test_sensitive_and_malformed_text(self):
        for value in ("x-api-key: abc123", "my_db_password=hunter2", "Authorization: Bearer abcdef12",
                      'token="eyJhbGciOi.eyJzdWIiOi.c2lnbmF0dXJl"', "jwt eyJhbGciOi.eyJzdWIiOi.c2lnbmF0dXJl",
                      "\x7fdel", "a\u0085b", "\0unsafe", "\u202ebidi", "GITHUB_TOKEN = 'sample'", "password: hidden",
                      "AWS_SECRET_ACCESS_KEY=example", "https://user:pass@example.test",
                      "-----BEGIN RSA PRIVATE KEY-----", "Bearer opaque-key", "x"*(MAX_FILE+1)):
            self.file.write_text(value, encoding="utf-8", newline="\n")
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
        if os.name == "nt":
            support.link_folder(self.root / "pipe.txt", self.temp)
        else:
            os.mkfifo(self.root / "pipe.txt")
        for path in ("link/outside.md", "victim.md", "hard.md", "pipe.txt"):
            for op in (self.read, self.create):
                with self.assertRaises(ValueError):
                    op(path)
            with self.assertRaises(ValueError):
                self.replace(hashlib.sha256(b"outside").hexdigest(), "changed", path)
        self.assertFalse(self.ro.call("workspace_search", {"query":"outside"})["matches"])
        self.assertEqual(self.outside.read_text(encoding="utf-8"), "outside")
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
        with mock.patch("host_os.sync_folder", side_effect=OSError(errno.EIO,"disk")):
            with self.assertRaisesRegex(ValueError, "^commit_unconfirmed$"):
                self.replace(old["sha256"],"check this")
        self.assertEqual(self.read()["content"],"check this")
        self.assertFalse(list(self.src.glob(".work-*")))

    def test_a_large_file_is_read_in_parts_of_whole_lines(self):
        text = "".join(f"줄 {n:05d} 내용입니다\n" for n in range(1, 3001))
        self.file.write_text(text, encoding="utf-8", newline="\n")
        raw = text.encode()
        self.assertGreater(len(raw), MAX_FILE)
        first = self.read()
        self.assertEqual((first["start_line"], first["total_lines"], first["truncated"]), (1, 3000, True))
        self.assertEqual((first["bytes"], first["sha256"]), (len(raw), hashlib.sha256(raw).hexdigest()))
        self.assertLessEqual(len(first["content"].encode()), MAX_FILE)
        self.assertTrue(first["content"].endswith("\n"))
        parts, part = [first["content"]], first
        while part["truncated"]:
            part = self.ro.call("workspace_read", {"path": "src/main.py", "start_line": part["end_line"] + 1})
            parts.append(part["content"])
        self.assertEqual("".join(parts), text)
        self.assertEqual(part["end_line"], 3000)
        piece = self.ro.call("workspace_read", {"path": "src/main.py", "start_line": 2999, "max_lines": 1})
        self.assertEqual((piece["content"], piece["end_line"], piece["truncated"]),
                         ("줄 02999 내용입니다\n", 2999, True))
        for args, reason in (({"start_line": 3001}, "line_out_of_range"), ({"start_line": 0}, None),
                             ({"max_lines": "2"}, None), ({"start_line": True}, None)):
            with self.subTest(args=args), self.assertRaises(ValueError) as refused:
                self.ro.call("workspace_read", {"path": "src/main.py", **args})
            self.assertEqual(str(refused.exception), reason or "invalid_workspace_request")
        self.file.write_text("x" * (MAX_FILE + 1), encoding="utf-8", newline="\n")
        with self.assertRaisesRegex(ValueError, "^line_too_long$"):
            self.read()
        self.file.write_text("y\n" * (MAX_LARGE // 2 + 1), encoding="utf-8", newline="\n")
        with self.assertRaisesRegex(ValueError, "^file_too_large$"):
            self.read()
        self.file.write_text("no newline at the end", encoding="utf-8", newline="\n")
        whole = self.ro.call("workspace_read", {"path": "src/main.py", "start_line": 1})
        self.assertEqual((whole["content"], whole["total_lines"], whole["truncated"]),
                         ("no newline at the end", 1, False))

    def edit(self, old, new, path="src/main.py", **more):
        return self.rw.call("workspace_edit", {"path": path, "old_text": old, "new_text": new, **more})

    def test_an_edit_replaces_one_exact_piece_and_keeps_the_rest(self):
        before = self.read()
        done = self.edit("print(45)", "print(46)")
        self.assertEqual(self.file.read_text(encoding="utf-8"), "안녕하세요\nprint(46)\n")
        self.assertEqual((done["replacements"], done["sha256"]), (1, self.read()["sha256"]))
        for old, new, more, reason in (
                ("print(45)", "x", {}, "text_not_found"), ("print(46)", "print(46)", {}, "no_change"),
                ("print(46)", "x", {"expected_sha256": before["sha256"]}, "stale_revision"),
                ("print(46)", "password: hunter2", {}, "sensitive_text"),
                ("", "x", {}, "invalid_workspace_request"), ("print(46)", "x", {"replace_all": 1}, None),
                ("print(46)", 7, {}, "invalid_text")):
            with self.subTest(old=old, new=new), self.assertRaises(ValueError) as refused:
                self.edit(old, new, **more)
            self.assertEqual(str(refused.exception), reason or "invalid_workspace_request")
        self.assertEqual(self.read()["sha256"], done["sha256"])
        self.file.write_text("a = 1\nb = 1\n", encoding="utf-8", newline="\n")
        with self.assertRaisesRegex(ValueError, "^text_not_unique$"):
            self.edit("= 1", "= 2")
        self.assertEqual(self.edit("= 1", "= 2", replace_all=True)["replacements"], 2)
        self.assertEqual(self.file.read_text(encoding="utf-8"), "a = 2\nb = 2\n")
        self.assertEqual(self.edit("b = 2\n", "", expected_sha256=self.read()["sha256"])["bytes"], 6)
        with self.assertRaisesRegex(ValueError, "^read_only$"):
            self.ro.call("workspace_edit", {"path": "src/main.py", "old_text": "a", "new_text": "b"})
        self.file.chmod(0o400 if os.name == "nt" else 0o700)
        with self.assertRaisesRegex(ValueError, "^write_denied$"):
            self.edit("a = 2", "a = 3")
        self.assertEqual(self.file.read_text(encoding="utf-8"), "a = 2\n")
        self.assertFalse(list(self.src.glob(".work-*")))

    def test_an_edit_reaches_a_file_too_large_for_one_call(self):
        text = "".join(f"value_{n} = {n}\n" for n in range(6000))
        self.file.write_text(text, encoding="utf-8", newline="\n")
        self.assertGreater(len(text), MAX_FILE)
        self.edit("value_5999 = 5999\n", "value_5999 = 'last'\n")
        self.assertEqual(self.file.read_text(encoding="utf-8"), text.replace("= 5999\n", "= 'last'\n"))

    def test_directories_are_made_moved_and_removed_without_overwriting(self):
        made = self.rw.call("workspace_mkdir", {"path": "docs"})
        self.assertEqual(made, {"path": "docs", "created": True})
        support.assert_private(self, self.root / "docs")
        for path, reason in (("docs", "already_exists"), ("none/deep", "not_found"), (".", "path_denied"),
                             (".hidden", "path_denied"), ("hooks", "path_denied"), ("../up", "path_denied")):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, f"^{reason}$"):
                self.rw.call("workspace_mkdir", {"path": path})
        with self.assertRaisesRegex(ValueError, "^read_only$"):
            self.ro.call("workspace_mkdir", {"path": "other"})
        moved = self.rw.call("workspace_move", {"path": "src/main.py", "to": "docs/guide.md"})
        self.assertEqual(moved, {"path": "src/main.py", "to": "docs/guide.md", "moved": "file"})
        self.assertFalse(self.file.exists())
        self.assertEqual(os.stat(self.root / "docs" / "guide.md").st_nlink, 1)
        self.assertEqual(self.read("docs/guide.md")["content"], "안녕하세요\nprint(45)\n")
        self.create("src/other.md", "kept")
        self.rw.call("workspace_mkdir", {"path": "box.md"})
        for args, reason in (
                ({"path": "docs/guide.md", "to": "src/other.md"}, "already_exists"),
                ({"path": "docs/guide.md", "to": "docs"}, "path_denied"),  # not a file name the tools serve
                ({"path": "docs/guide.md", "to": "box.md"}, "already_exists"),  # a folder by that name
                ({"path": "docs/guide.md", "to": "docs/tool.exe"}, "path_denied"),
                ({"path": "docs/guide.md", "to": "conftest.py"}, "path_denied"),
                ({"path": "docs/guide.md", "to": ".env"}, "path_denied"),
                ({"path": "docs/guide.md", "to": "../outside.md"}, "path_denied"),
                ({"path": "docs/guide.md", "to": "none/guide.md"}, "not_found"),
                ({"path": "docs/absent.md", "to": "docs/new.md"}, "not_found"),
                ({"path": "docs/guide.md", "to": "docs/new.md", "expected_sha256": "0" * 64}, "stale_revision"),
                ({"path": "docs", "to": "docs/inner"}, "move_into_itself"),
                ({"path": ".", "to": "docs/all"}, "path_denied")):
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, f"^{reason}$"):
                self.rw.call("workspace_move", args)
        self.assertEqual((self.root / "src" / "other.md").read_text(encoding="utf-8"), "kept")
        # A rename would silently replace an empty directory. The move refuses it first.
        self.rw.call("workspace_mkdir", {"path": "empty"})
        with self.assertRaisesRegex(ValueError, "^already_exists$"):
            self.rw.call("workspace_move", {"path": "docs", "to": "empty"})
        self.assertTrue((self.root / "docs" / "guide.md").exists())
        self.assertEqual(self.rw.call("workspace_move", {"path": "docs", "to": "src/manual"})["moved"], "directory")
        self.assertEqual(self.read("src/manual/guide.md")["bytes"], 26)
        with self.assertRaisesRegex(ValueError, "^read_only$"):
            self.ro.call("workspace_move", {"path": "src/other.md", "to": "src/else.md"})
        self.assertEqual(self.outside.read_text(encoding="utf-8"), "outside")

    def test_a_delete_needs_the_version_that_was_read(self):
        digest = self.read()["sha256"]
        (self.root / "link.md").symlink_to(self.outside)
        if os.name == "nt":
            support.link_folder(self.root / "pipe.txt", self.temp)
        else:
            os.mkfifo(self.root / "pipe.txt")
        for args, reason in (({"path": "src/main.py"}, "sha256_required"),
                             ({"path": "src/main.py", "expected_sha256": "0" * 64}, "stale_revision"),
                             ({"path": "src/main.py", "expected_sha256": "short"}, "invalid_workspace_request"),
                             ({"path": "src"}, "directory_not_empty"),
                             ({"path": "src", "expected_sha256": digest}, "invalid_workspace_request"),
                             ({"path": "link.md", "expected_sha256": hashlib.sha256(b"outside").hexdigest()},
                              "unsafe_file"),
                             ({"path": "pipe.txt", "expected_sha256": digest}, "unsafe_file"),
                             ({"path": "src/absent.py", "expected_sha256": digest}, "not_found"),
                             ({"path": "src/main", "expected_sha256": digest}, "not_found"),
                             ({"path": "."}, "path_denied"), ({"path": ".git"}, "path_denied")):
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, f"^{reason}$"):
                self.rw.call("workspace_delete", args)
        with self.assertRaisesRegex(ValueError, "^read_only$"):
            self.ro.call("workspace_delete", {"path": "src/main.py", "expected_sha256": digest})
        self.assertTrue(self.file.exists() and (self.root / "link.md").is_symlink())
        self.assertEqual(self.outside.read_text(encoding="utf-8"), "outside")
        self.assertEqual(self.rw.call("workspace_delete", {"path": "src/main.py", "expected_sha256": digest}),
                         {"path": "src/main.py", "deleted": "file"})
        self.assertEqual(self.rw.call("workspace_delete", {"path": "src"}), {"path": "src", "deleted": "directory"})
        self.assertFalse(self.src.exists())

    def test_delete_and_move_keep_what_write_protects(self):
        digest = self.read()["sha256"]
        for mode in ((0o444,) if os.name == "nt" else (0o444, 0o755)):
            self.file.chmod(mode)
            for name, args in (("workspace_delete", {"path": "src/main.py", "expected_sha256": digest}),
                               ("workspace_move", {"path": "src/main.py", "to": "src/other.py"})):
                with self.subTest(mode=oct(mode), name=name), self.assertRaisesRegex(ValueError, "^write_denied$"):
                    self.rw.call(name, args)
        self.file.chmod(0o644)
        self.assertEqual(self.read()["sha256"], digest)
        # Moving a folder moves what is in it. Only what the tools could move one by one goes along.
        pkg = self.root / "pkg"
        pkg.mkdir()
        (pkg / "mod.py").write_text("x = 1\n", encoding="utf-8", newline="\n")
        (pkg / "inner").mkdir()
        (pkg / "inner" / "notes.md").write_text("ok", encoding="utf-8", newline="\n")
        def plant(name):
            path = pkg / "inner" / name
            if name == ".git":
                path.mkdir()
            elif name == "link.md":
                path.symlink_to(self.outside)
            else:
                path.write_text("x", encoding="utf-8", newline="\n")
                path.chmod((0o444 if os.name == "nt" else 0o755) if name == "run.py" else 0o644)
            return path
        for name in (".env", "conftest.py", "run.py", ".git", "link.md", "tool.exe"):
            path = plant(name)
            with self.subTest(entry=name), self.assertRaisesRegex(ValueError, "^directory_not_served$"):
                self.rw.call("workspace_move", {"path": "pkg", "to": "tests"})
            if os.name == "nt" and name == "run.py":
                path.chmod(0o644)
            path.rmdir() if path.is_dir() and not path.is_symlink() else path.unlink()
        self.assertEqual(self.rw.call("workspace_move", {"path": "pkg", "to": "tests"})["moved"], "directory")
        self.assertEqual((self.root / "tests" / "inner" / "notes.md").read_text(encoding="utf-8"), "ok")

    def test_a_move_out_of_a_locked_folder_leaves_one_name(self):
        locked = self.root / "locked"
        locked.mkdir()
        (locked / "a.md").write_text("a", encoding="utf-8", newline="\n")
        if os.name == "nt":
            import subprocess
            for path, right in ((locked, "DC"), (locked / "a.md", "D")):
                subprocess.run(["icacls", str(path), "/deny", support.EVERYONE + f":({right})"],
                               capture_output=True, check=True)
                self.addCleanup(subprocess.run, ["icacls", str(path), "/remove:d", support.EVERYONE],
                                capture_output=True, check=True)
        else:
            locked.chmod(0o555)
            self.addCleanup(locked.chmod, 0o755)
        with self.assertRaisesRegex(ValueError, "^workspace_unavailable$"):
            self.rw.call("workspace_move", {"path": "locked/a.md", "to": "a.md"})
        self.assertEqual(((locked / "a.md").stat().st_nlink, (self.root / "a.md").exists()), (1, False))
        self.assertEqual(self.read("locked/a.md")["content"], "a")

    def test_a_folder_held_by_another_change_is_reported_as_busy(self):
        digest = self.read()["sha256"]
        holder = support.python("import sys,host_os\nfolder=host_os.open(sys.argv[1],host_os.O_DIRECTORY)\n"
                                "with host_os.folder_lock(folder):\n print('held',flush=True)\n sys.stdin.read()",
                                self.src)
        self.addCleanup(holder.communicate, timeout=10)
        self.assertEqual(holder.stdout.readline().strip(), "held")
        for name, args in (("workspace_write", {"path": "src/main.py", "content": "x", "expected_sha256": digest}),
                           ("workspace_edit", {"path": "src/main.py", "old_text": "45", "new_text": "46"}),
                           ("workspace_mkdir", {"path": "src/inner"}),
                           ("workspace_delete", {"path": "src/main.py", "expected_sha256": digest}),
                           ("workspace_move", {"path": "src/main.py", "to": "moved.py"})):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "^busy$"):
                self.rw.call(name, args)
        self.assertEqual(self.read()["sha256"], digest)
        self.assertFalse((self.root / "moved.py").exists())

    def test_an_edit_that_grows_a_file_past_its_limit_says_so(self):
        self.file.write_text("x" * (MAX_LARGE - 13) + "END", encoding="utf-8", newline="\n")
        with self.assertRaisesRegex(ValueError, "^text_too_large$"):
            self.edit("END", "END" + "y" * 97)
        self.assertEqual(self.file.stat().st_size, MAX_LARGE - 10)

    def test_a_folder_is_not_moved_into_itself_under_another_spelling(self):
        for name, alias in (("m", "M"), ("café", "cafe\u0301")):
            self.rw.call("workspace_mkdir", {"path": name})
            # Where the volume ignores case and composition the other spelling is the same folder;
            # elsewhere it names nothing.
            code = "move_into_itself" if (self.root / alias).exists() else "not_found"
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, f"^{code}$"):
                self.rw.call("workspace_move", {"path": name, "to": alias + "/inner"})
        self.assertEqual(self.rw.call("workspace_move", {"path": "m", "to": "M"})["moved"], "directory")
        self.assertIn("M", os.listdir(self.root))  # a change of case alone is a rename
        self.assertNotIn("m", os.listdir(self.root))

    def test_a_folder_moves_into_another_folder_whose_name_differs_only_in_case(self):
        self.rw.call("workspace_mkdir", {"path": "m"})
        try:
            (self.root / "M").mkdir()
        except FileExistsError:
            self.skipTest("requires a case-sensitive filesystem")
        self.assertEqual(self.rw.call("workspace_move", {"path": "m", "to": "M/inner"})["moved"], "directory")
        self.assertEqual(os.listdir(self.root / "M"), ["inner"])
        self.assertNotIn("m", os.listdir(self.root))

    def test_a_folder_is_moved_only_where_its_files_stay_reachable(self):
        deep = self.root.joinpath("pkg", *"abcdefghi")
        deep.mkdir(parents=True)
        (deep / "x.md").write_text("deep", encoding="utf-8", newline="\n")
        target = "/".join("t" + str(n) for n in range(1, 8))
        self.root.joinpath(*target.split("/")).mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "^directory_not_served$"):
            self.rw.call("workspace_move", {"path": "pkg", "to": target + "/pkg"})
        self.assertEqual(self.rw.call("workspace_move", {"path": "pkg", "to": "t1/pkg"})["moved"], "directory")
        self.assertEqual(self.read("t1/pkg/a/b/c/d/e/f/g/h/i/x.md")["content"], "deep")

    def test_a_search_skips_a_file_that_does_not_fit_and_goes_on(self):
        (self.root / "fixtures.json").write_text("a\n" * 346000, encoding="utf-8", newline="\n")
        (self.root / "notes.md").write_text("b\n" * 214000, encoding="utf-8", newline="\n")
        found = self.ro.call("workspace_search", {"query": "print("})
        self.assertEqual((found["matches"], found["truncated"]),
                         ([{"path": "src/main.py", "line": 2, "snippet": "print(45)"}], True))

    def test_bounded_recursion(self):
        self.file.write_text("needle\n"*100, encoding="utf-8", newline="\n")
        (self.src/"hide.txt").write_text("needle\nsecret = 'never'\n", encoding="utf-8", newline="\n")
        (self.src/".hidden.py").write_text("needle\n", encoding="utf-8", newline="\n")
        result = self.ro.call("workspace_search", {"query":"needle","path":"src"})
        self.assertTrue(result["truncated"])
        self.assertEqual(len(result["matches"]),32)
        self.assertTrue(all(x["path"]=="src/main.py" for x in result["matches"]))


@skipUnless(workspace.confinement(), "needs macOS sandbox-exec, outside any other sandbox")
class CommandTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.temp = Path(tmp.name).resolve()
        self.root = self.temp / "프로젝트"  # a name that the rules must quote as it is
        self.root.mkdir()
        (self.root / "notes.txt").write_text("inside", encoding="utf-8", newline="\n")
        (self.root / ".git").mkdir()
        (self.root / ".git" / "config").write_text("[core]\n", encoding="utf-8", newline="\n")
        self.outside = self.temp / "outside.md"
        self.outside.write_text("outside-secret", encoding="utf-8", newline="\n")
        self.ws = self.space()

    def space(self, **options):
        ws = Workspace(str(self.root), allow_write=True, allow_exec=True, **options)
        self.addCleanup(ws.close)
        return ws

    def run_command(self, command, ws=None, guard=workspace.idle, **args):
        ws = ws or self.ws
        return ws.run(ws.plan({"command": command, **args}, 3600), guard)

    def test_a_request_is_checked_before_anything_starts(self):
        plain = Workspace(str(self.root), allow_write=True)
        with self.assertRaisesRegex(ValueError, "^exec_disabled$"):
            plain.plan({"command": "true"}, 60)
        with self.assertRaises(ValueError):
            plain.call("workspace_exec", {"command": "true"})
        with self.assertRaises(ValueError):
            self.ws.call("workspace_exec", {"command": "true"})  # never under the file lock
        for args, reason in (({"command": ""}, "invalid_command"), ({"command": " \n"}, "invalid_command"),
                             ({"command": "echo \x1b[1m"}, "invalid_command"),
                             ({"command": "a\rb"}, "invalid_command"), ({"command": 7}, "invalid_command"),
                             ({"command": "x" * 4097}, "invalid_command"),
                             ({"command": "true", "timeout_seconds": 0}, "invalid_timeout"),
                             ({"command": "true", "timeout_seconds": 301}, "invalid_timeout"),
                             ({"command": "true", "timeout_seconds": "5"}, "invalid_timeout"),
                             ({"command": "true", "path": "absent"}, "not_found"),
                             ({"command": "true", "path": "../up"}, "path_denied"),
                             ({"command": "true", "path": ".git"}, "path_denied"),
                             ({"command": "true", "shell": "zsh"}, "invalid_workspace_request"),
                             ({}, "invalid_workspace_request")):
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, f"^{reason}$"):
                self.ws.plan(args, 60)
        self.assertEqual(self.ws.plan({"command": "true"}, 60), {"command": "true", "cwd": ".", "timeout": 60})
        # A command never outlives the job: its time is cut to what the job has left.
        self.assertEqual(self.ws.plan({"command": "true", "timeout_seconds": 300}, 7)["timeout"], 7)
        for options in ({"readable": ["relative"]}, {"readable": [str(self.temp / "absent")]},
                        {"protect": [str(self.temp / "absent")]}, {"protect": ["relative"]}):
            with self.assertRaisesRegex(ValueError, "^invalid_exec_read$"):
                Workspace(str(self.root), allow_write=True, allow_exec=True, **options)

    def test_a_command_runs_in_the_project_and_reports_its_end(self):
        (self.root / "sub").mkdir()
        done = self.run_command("pwd; echo to-stderr >&2; echo made > made.txt; exit 3", path="sub")
        self.assertEqual((done["outcome"], done["exit_code"], done["cwd"]), ("exited", 3, "sub"))
        self.assertEqual(done["output"], f"{self.root}/sub\nto-stderr\n")
        self.assertEqual(done["output_sha256"], hashlib.sha256(done["output"].encode()).hexdigest())
        self.assertEqual((done["output_bytes"], done["truncated"], done["withheld_lines"]),
                         (len(done["output"].encode()), False, 0))
        self.assertEqual((self.root / "sub" / "made.txt").read_text(encoding="utf-8"), "made\n")
        home = self.run_command('echo "$HOME"; echo "$TMPDIR"; echo x > "$TMPDIR/t" && cat "$TMPDIR/t"')
        scratch, temp, written = home["output"].split()
        self.assertEqual((os.path.dirname(scratch), written), (os.path.dirname(temp), "x"))
        self.assertNotEqual(scratch, os.path.expanduser("~"))
        self.ws.close()
        self.assertFalse(os.path.exists(scratch))

    def test_a_command_cannot_leave_the_project(self):
        escape = self.temp / "escape.txt"
        home = Path(os.path.expanduser("~"))
        done = self.run_command(
            f"cat '{self.outside}'; echo x > '{escape}'; echo x >> '{self.outside}'; ls '{home}';"
            f" ln '{self.outside}' hard.md; ln -s '{self.outside}' soft.md; cat soft.md hard.md;"
            " echo x > .git/hooked; echo x >> .git/config; cat .git/config; kill -0 $PPID; echo last")
        lines = done["output"].splitlines()
        self.assertEqual((lines[-3], lines[-1]), ("[core]", "last"))  # reading its own .git is allowed
        self.assertNotIn("outside-secret", done["output"])
        self.assertFalse(escape.exists() or (self.root / "hard.md").exists()
                         or (self.root / ".git" / "hooked").exists())
        self.assertEqual(self.outside.read_text(encoding="utf-8"), "outside-secret")
        self.assertEqual((self.root / ".git" / "config").read_text(encoding="utf-8"), "[core]\n")
        self.assertEqual(done["output"].count("Operation not permitted"), 9)  # all but the last two commands

    def test_terminals_and_system_databases_stay_closed(self):
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        os.write(master, b"typed-secret\n")
        tty = os.ttyname(slave)
        closed = [tty, "/dev/console", "/dev", "/private/var/db"] + \
                 [p for p in ("/opt/homebrew/var", "/usr/local/var") if os.path.isdir(p)]
        done = self.run_command(f"head -c 20 {tty}; cat /dev/console; " + "; ".join(f"ls {p}" for p in closed[2:]))
        self.assertNotIn("typed-secret", done["output"])
        for path in closed:
            self.assertIn(f"{path}: Operation not permitted", done["output"])
        # What every program needs stays open: the standard streams, random bytes and the local time zone.
        used = self.run_command("echo out > /dev/stdout; echo err > /dev/stderr; head -c 4 /dev/urandom | wc -c;"
                                " python3 -c \"import time; print(time.strftime('%z'))\"")
        self.assertEqual(used["output"].split(), ["out", "err", "4", time.strftime("%z")])

    def test_no_git_folder_or_file_is_written_at_any_depth(self):
        (self.root / "nested" / ".git").mkdir(parents=True)
        (self.root / "nested" / ".git" / "config").write_text("[core]\n", encoding="utf-8", newline="\n")
        (self.root / "sub").mkdir()
        (self.root / "sub" / ".git").write_text("gitdir: ../.git/modules/sub\n", encoding="utf-8", newline="\n")
        done = self.run_command("echo x >> nested/.git/config; echo x > nested/.GIT/hook; rm sub/.git;"
                                " echo x > sub/.git; mkdir -p fresh/.git; echo x > .Git/config; mkdir -p other/.GIT;"
                                " echo end")
        self.assertEqual((done["output"].count("Operation not permitted"), done["output"].splitlines()[-1]), (7, "end"))
        self.assertEqual((self.root / "nested" / ".git" / "config").read_text(encoding="utf-8"), "[core]\n")
        self.assertEqual((self.root / "sub" / ".git").read_text(encoding="utf-8"), "gitdir: ../.git/modules/sub\n")
        self.assertEqual(sorted(p.name for p in (self.root / "nested" / ".git").iterdir()), ["config"])
        self.assertFalse((self.root / "fresh" / ".git").exists() or (self.root / "other" / ".GIT").exists())
        # Names that only begin like it stay writable.
        fine = self.run_command("echo x > .gitignore && mkdir -p .github && echo y > .github/ci.yml && echo ok")
        self.assertEqual(fine["output"], "ok\n")

    def test_no_socket_opens_unless_the_owner_allowed_it(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            probe = f"/usr/bin/nc -z -w 2 127.0.0.1 {listener.getsockname()[1]}"
            self.assertNotEqual(self.run_command(probe)["exit_code"], 0)
            self.assertEqual(self.run_command(probe, self.space(sockets=True))["exit_code"], 0)

    def test_an_owner_chosen_folder_is_readable_and_a_protected_one_is_not(self):
        shared = self.temp / "shared"
        shared.mkdir()
        (shared / "tool.txt").write_text("shared-tool\n", encoding="utf-8", newline="\n")
        vault = self.root / "vault"
        vault.mkdir()
        (vault / "key.txt").write_text("vault-key\n", encoding="utf-8", newline="\n")
        command = f"cat '{shared}/tool.txt'; cat vault/key.txt; echo x > '{shared}/new.txt'; echo end"
        plain = self.run_command(command)["output"].splitlines()
        self.assertEqual((plain[1], plain[-1]), ("vault-key", "end"))
        self.assertNotIn("shared-tool", plain)
        ws = self.space(readable=[str(shared)], protect=[str(vault)])
        output = self.run_command(command, ws)["output"]
        self.assertEqual((output.splitlines()[0], output.splitlines()[-1]), ("shared-tool", "end"))
        self.assertNotIn("vault-key", output)
        self.assertFalse((shared / "new.txt").exists())

    def test_a_command_ends_at_its_timeout_or_when_the_job_may_not_continue(self):
        late = self.run_command("echo begun; sleep 30", timeout_seconds=1)
        self.assertEqual((late["outcome"], late["exit_code"], late["output"]), ("timed_out", None, "begun\n"))
        self.assertLess(late["seconds"], 15)
        stopped = self.run_command("sleep 30", guard=lambda done, left: True)
        self.assertEqual((stopped["outcome"], stopped["exit_code"]), ("stopped", None))

    def ended(self, pid):
        """Wait for the exact event: the end of a process that a command left behind."""
        queue = select.kqueue()
        self.addCleanup(queue.close)
        try:
            queue.control([select.kevent(pid, select.KQ_FILTER_PROC, select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                                         select.KQ_NOTE_EXIT)], 0)
        except ProcessLookupError:
            return  # already gone
        self.assertEqual(len(queue.control(None, 1, 20)), 1, pid)

    def test_what_a_command_left_running_ends_with_it(self):
        # Left in the shell's process group, and in a process group of its own.
        for command in ("sleep 300 & echo $!", "set -m; sleep 300 & echo $!"):
            done = self.run_command(command)
            self.assertEqual((done["outcome"], done["exit_code"]), ("exited", 0))
            self.ended(int(done["output"]))
        # A process that moved to its own group, still running when the command's time is up.
        mover = ("mkfifo ready; python3 -c 'import os,time; os.setpgid(0,0); w=open(\"ready\",\"w\");"
                 " w.write(str(os.getpid())+chr(10)); w.close(); time.sleep(300)' & read pid < ready; echo $pid;"
                 " sleep 30")
        late = self.run_command(mover, timeout_seconds=2)
        self.assertEqual(late["outcome"], "timed_out")
        self.ended(int(late["output"]))

    def test_output_is_bounded_and_credential_like_lines_are_withheld(self):
        size = OUTPUT_HEAD + OUTPUT_TAIL + 50000
        big = self.run_command(f"echo first; yes filler | head -c {size}; echo last")
        self.assertEqual((big["output_bytes"], big["truncated"]), (size + 11, True))
        self.assertLess(len(big["output"].encode()), OUTPUT_HEAD + OUTPUT_TAIL + 64)
        self.assertTrue(big["output"].startswith("first\n") and big["output"].endswith("last\n"))
        # Lines broken by the cut are left out whole. The marker counts every byte not shown.
        head, marker, tail = re.split(r"(\[\d+ bytes left out\]\n)", big["output"])
        self.assertEqual((set(head.splitlines()[1:]), set(tail.splitlines()[:-1])), ({"filler"}, {"filler"}))
        self.assertEqual(int(marker[1:].split()[0]) + len(head) + len(tail), big["output_bytes"])
        # A line with a token that the cut would split is left out, not returned in part.
        split = self.run_command(f"printf '%{OUTPUT_HEAD - 12}s' '' | tr ' ' x; echo ' sk-a1b2c3d4e5f6g7h8i9';"
                                 f" yes filler | head -c {OUTPUT_TAIL + 1000}")
        self.assertTrue(split["truncated"])
        self.assertNotIn("sk-", split["output"])
        # A private key header withholds everything, also where the cut leaves it out or splits it.
        for before in (20000, OUTPUT_HEAD - 13):
            hidden = self.run_command(f"printf '%{before}s' '' | tr ' ' x; echo '-----BEGIN RSA PRIVATE KEY-----';"
                                      f" yes MIIabc | head -c {OUTPUT_HEAD + OUTPUT_TAIL}")
            self.assertEqual((hidden["output"], hidden["truncated"]), ("", True), before)
        stream = workspace._Capture()
        stream.add(b"ok\n-----BEGIN RSA PRI")
        stream.add(b"VATE KEY-----\nMIIabc\n")
        self.assertEqual(stream.text()[0], "")
        mixed = self.run_command("echo ok; echo 'password: hunter2'; printf 'a\\033[1mb\\r\\n'; echo done")
        self.assertEqual((mixed["output"], mixed["withheld_lines"]),
                         ("ok\n[withheld: looks like a credential]\na\ufffd[1mb\ndone\n", 1))
        key = self.run_command("echo before; echo '-----BEGIN RSA PRIVATE KEY-----'; echo MIIabc")
        self.assertEqual((key["output"], key["withheld_lines"]), ("", 4))
