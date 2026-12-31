"""Release artifacts come from an exact clean commit, with no private runtime data."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile

from ledger import MODELS


BUILDER = Path(__file__).resolve().parents[1] / "tools" / "build_release.py"


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.repo = self.home / "candidate"
        (self.repo / "tools").mkdir(parents=True)
        shutil.copyfile(BUILDER, self.repo / "tools" / "build_release.py")
        (self.repo / ".gitignore").write_text("dist/\n*.key\n.env*\n*.sqlite*\nlogs/\n", encoding="utf-8", newline="\n")
        (self.repo / "ledger.py").write_text(
            "MODELS = " + repr(MODELS) + "\nVERSION = '0.6.0'\n"
            "raise RuntimeError('release metadata must not execute source')\n", encoding="utf-8", newline="\n")
        (self.repo / "README.md").write_text("# Source fixture\n한글 소스 검증\n", encoding="utf-8", newline="\n")
        (self.repo / "docs").mkdir()
        (self.repo / "docs" / "한글.md").write_text("인코딩 보존\n", encoding="utf-8", newline="\n")
        launcher = self.repo / "run.sh"
        launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8", newline="\n")
        launcher.chmod(0o755)
        self.git("init", "-q")
        self.git("config", "user.name", "Offline Release Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        self.git("config", "core.fileMode", "true")
        self.git("config", "core.symlinks", "true")
        self.git("config", "core.autocrlf", "false")
        self.git("config", "core.hooksPath", str(self.home / "no-hooks"))
        self.git("add", ".")
        self.git("commit", "-qm", "Release fixture")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args], stderr=subprocess.STDOUT)

    def build(self, *, repo=None, status=0, env=None):
        repo = self.repo if repo is None else repo
        result = subprocess.run([sys.executable, "-B", str(repo / "tools" / "build_release.py"),
                                 "--output", "dist"], cwd=repo, capture_output=True, encoding="utf-8",
                                timeout=30, env=env)
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        return result

    def artifacts(self, repo=None):
        output = (self.repo if repo is None else repo) / "dist"
        return {path.name: path.read_bytes() for path in output.iterdir() if path.is_file()}

    def test_clean_clone_builds_identical_archive_manifest_and_checksums(self):
        self.build()
        first = self.artifacts()
        clone = self.home / "second-checkout"
        subprocess.run(["git", "clone", "-q", "--no-local", str(self.repo), str(clone)],
                       check=True, capture_output=True)
        os.utime(clone / "README.md", (1234567890, 1234567890))
        self.build(repo=clone, env={**os.environ, "TZ":"Pacific/Honolulu"})
        self.assertEqual(first, self.artifacts(clone))
        self.build()
        self.assertEqual(first, self.artifacts())
        self.assertEqual(self.git("status", "--porcelain=v1", "--untracked-files=all"), b"")

    def test_every_archived_byte_and_mode_matches_the_manifest_and_committed_blob(self):
        self.build()
        files = self.artifacts()
        manifest_name = next(name for name in files if name.endswith(".manifest.json"))
        manifest = json.loads(files[manifest_name])
        self.assertEqual(manifest["commit"], self.git("rev-parse", "HEAD").decode().strip())
        self.assertEqual(manifest["tree"], self.git("rev-parse", "HEAD^{tree}").decode().strip())
        self.assertEqual(manifest["provider"], MODELS[0])
        expected = "Duet2api" if MODELS[0] == "duetomation" else "Muse2api"
        self.assertEqual(manifest["archive"], expected + "-0.6.0.zip")
        prefix = expected + "-0.6.0/"
        with zipfile.ZipFile(self.repo / "dist" / manifest["archive"]) as archive:
            self.assertEqual(archive.namelist(), [prefix + item["path"] for item in manifest["files"]])
            for item in manifest["files"]:
                info = archive.getinfo(prefix + item["path"])
                raw = archive.read(info)
                committed = self.git("cat-file", "blob", item["git_blob"])
                self.assertEqual(raw, committed)
                self.assertEqual(hashlib.sha256(raw).hexdigest(), item["sha256"])
                self.assertEqual(len(raw), item["size"])
                self.assertEqual(info.date_time, (1980, 1, 1, 0, 0, 0))
                self.assertEqual(info.compress_type, zipfile.ZIP_STORED)
                self.assertEqual(info.external_attr >> 16, stat.S_IFREG | int(item["mode"][-3:], 8))
        checksums = {}
        for line in files["SHA256SUMS"].decode("ascii").splitlines():
            digest, name = line.split("  ", 1)
            checksums[name] = digest
        self.assertEqual(set(checksums), {manifest_name, manifest["archive"]})
        for name, digest in checksums.items():
            self.assertEqual(digest, hashlib.sha256(files[name]).hexdigest())

    def test_dirty_staged_and_untracked_candidates_are_refused(self):
        readme = self.repo / "README.md"
        original = readme.read_bytes()
        readme.write_bytes(b"uncommitted fixture\n")
        self.assertIn("clean Git checkout", self.build(status=1).stderr)
        self.git("add", "README.md")
        self.assertIn("clean Git checkout", self.build(status=1).stderr)
        self.git("reset", "-q", "HEAD", "--", "README.md")
        readme.write_bytes(original)
        unknown = self.repo / "untracked.txt"
        unknown.write_text("not committed", encoding="utf-8", newline="\n")
        self.assertIn("clean Git checkout", self.build(status=1).stderr)
        self.assertFalse((self.repo / "dist").exists())

    def test_private_artifacts_are_excluded_even_when_tracked(self):
        names = ("owner.key", ".env.production", "jobs.sqlite3-wal", "logs/server.log", "server.lock",
                 "browser/default/Cookies", "receipts/latest.json", "state/api-product.json")
        for name in names:
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("synthetic private fixture", encoding="utf-8", newline="\n")
        self.git("add", "-f", "--", *names)
        self.git("commit", "-qm", "Tracked private fixture")
        (self.repo / "untracked.key").write_text("ignored synthetic fixture", encoding="utf-8", newline="\n")
        self.build()
        files = self.artifacts()
        manifest = json.loads(next(raw for name, raw in files.items() if name.endswith(".manifest.json")))
        self.assertEqual(manifest["excluded_file_count"], len(names))
        self.assertFalse(set(names) & {item["path"] for item in manifest["files"]})
        with zipfile.ZipFile(self.repo / "dist" / manifest["archive"]) as archive:
            self.assertNotIn(b"synthetic private fixture", b"".join(archive.read(name) for name in archive.namelist()))

    def test_tracked_symlinks_and_private_key_material_are_refused(self):
        (self.repo / "linked-source.py").symlink_to("ledger.py")
        self.git("add", "linked-source.py")
        self.git("commit", "-qm", "Symlink fixture")
        self.assertIn("without symlinks", self.build(status=1).stderr)
        self.git("rm", "-q", "linked-source.py")
        material = "-----BEGIN " + "PRIVATE KEY-----\nsynthetic invalid fixture\n-----END PRIVATE KEY-----\n"
        (self.repo / "source.txt").write_text(material, encoding="utf-8", newline="\n")
        self.git("add", "source.txt")
        self.git("commit", "-qm", "Private key fixture")
        self.assertIn("private key material", self.build(status=1).stderr)
        self.assertFalse((self.repo / "dist").exists())


if __name__ == "__main__":
    unittest.main()
