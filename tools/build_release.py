#!/usr/bin/env python3
"""Build a reproducible source release from a clean Git commit, without importing it.

ZIP entries contain committed blobs, with fixed timestamps and stored bytes so
different zlib versions cannot change the archive. The adjacent manifest records
each blob and its SHA-256. Only source files are read; private runtime artifacts
and dependency/build directories are excluded even if somebody tracked them.
"""
import argparse
import ast
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import tempfile
import unicodedata
import zipfile


PRODUCTS = {"duetomation": "Duet2api", "musemation": "Muse2api"}
PRIVATE_DIRS = {
    ".git", ".venv", "venv", "node_modules", "__pycache__", ".cache",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", ".duetomation", ".musemation",
    "dist", "build", "browser", "profiles", "receipts", "logs", "state",
    "secrets", "credentials",
}
PRIVATE_NAMES = {
    ".ds_store", ".npmrc", ".pypirc", "api-product.json", "bridge-profile.json",
    "credentials.json", "cookies.json", "session.json", "id_rsa", "id_ed25519", "server.lock",
}
PRIVATE_SUFFIXES = (".key", ".pem", ".p12", ".pfx", ".db", ".log", ".pid",
                    ".pyc", ".pyo", ".zip", ".tar", ".tar.gz", ".tgz")
STAMP = (1980, 1, 1, 0, 0, 0)


class ReleaseError(Exception):
    pass


def git(root, *args):
    result = subprocess.run(["git", "--no-replace-objects", "-C", str(root), *args],
                            capture_output=True, check=False)
    if result.returncode:
        raise ReleaseError("Git could not inspect the release checkout: " +
                           result.stderr.decode("utf-8", "replace").strip())
    return result.stdout


def clean(root, commit=None):
    if Path(git(root, "rev-parse", "--show-toplevel").decode().strip()).resolve() != root:
        raise ReleaseError("Run the tracked builder from this repository's root checkout.")
    if git(root, "status", "--porcelain=v1", "--untracked-files=all"):
        raise ReleaseError("A release requires a clean Git checkout, including untracked files.")
    head = git(root, "rev-parse", "--verify", "HEAD").decode().strip()
    if commit is not None and head != commit:
        raise ReleaseError("HEAD changed while building. Rebuild from the intended clean commit.")
    return head


def excluded(name):
    parts = PurePosixPath(name).parts
    folded = [part.casefold() for part in parts]
    leaf = folded[-1]
    return (any(part in PRIVATE_DIRS for part in folded)
            or leaf in PRIVATE_NAMES or leaf.startswith(".env")
            or ".sqlite" in leaf or ".log." in leaf or leaf.endswith(PRIVATE_SUFFIXES))


def source_files(root, commit):
    files, omitted, portable = [], 0, set()
    for row in git(root, "ls-tree", "-r", "-z", "--full-tree", commit).split(b"\0"):
        if not row:
            continue
        metadata, raw_name = row.split(b"\t", 1)
        mode, kind, blob = metadata.decode("ascii").split()
        try:
            name = raw_name.decode("utf-8")
        except UnicodeError:
            raise ReleaseError("Source paths must use UTF-8.") from None
        path = PurePosixPath(name)
        if (path.is_absolute() or ".." in path.parts or "\\" in name
                or any(ord(char) < 32 or ord(char) == 127 for char in name)):
            raise ReleaseError("Unsupported source path in the Git tree.")
        if excluded(name):
            omitted += 1
            continue
        if kind != "blob" or mode not in ("100644", "100755"):
            raise ReleaseError("Release source must use regular files, without symlinks or submodules: " + name)
        spelling = unicodedata.normalize("NFC", name).casefold()
        if spelling in portable:
            raise ReleaseError("Source paths collide on case-insensitive filesystems: " + name)
        portable.add(spelling)
        data = git(root, "cat-file", "blob", blob)
        if data.startswith(b"version https://git-lfs.github.com/spec/v1\n"):
            raise ReleaseError("Git LFS pointers are not distributable source files: " + name)
        if re.search(rb"(?m)^-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----\r?$", data):
            raise ReleaseError("A tracked source file contains private key material: " + name)
        files.append({"path": name, "mode": mode, "git_blob": blob,
                      "size": len(data), "sha256": hashlib.sha256(data).hexdigest(), "data": data})
    files.sort(key=lambda item: item["path"].encode("utf-8"))
    return files, omitted


def identity(files):
    ledger = next((item["data"] for item in files if item["path"] == "ledger.py"), None)
    if ledger is None:
        raise ReleaseError("The commit has no ledger.py.")
    values = {}
    try:
        for node in ast.parse(ledger.decode("utf-8")).body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id in ("VERSION", "MODELS"):
                        values[target.id] = ast.literal_eval(node.value)
    except (SyntaxError, ValueError, UnicodeError):
        raise ReleaseError("VERSION and MODELS must be literal release metadata in ledger.py.") from None
    models, version = values.get("MODELS"), values.get("VERSION")
    if not isinstance(models, tuple) or len(models) != 1 or models[0] not in PRODUCTS:
        raise ReleaseError("The committed ledger must identify Duetomation or Musemation.")
    if not isinstance(version, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9.-]+)?", version):
        raise ReleaseError("The committed VERSION must be a semantic version.")
    return models[0], version


def build(root, output):
    root, output = Path(root).resolve(), Path(output).resolve()
    commit = clean(root)
    files, omitted = source_files(root, commit)
    provider, version = identity(files)
    product = PRODUCTS[provider]
    stem = product + "-" + version
    try:
        inside = output.relative_to(root)
    except ValueError:
        inside = None
    if inside is not None:
        prefix = inside.as_posix().rstrip("/") + "/"
        if inside == Path(".") or ".git" in inside.parts or any(
                item["path"] == inside.as_posix() or item["path"].startswith(prefix) for item in files):
            raise ReleaseError("Use a dedicated output directory outside tracked source paths.")
    tree = git(root, "rev-parse", commit + "^{tree}").decode().strip()
    manifest = {
        "schema": 1, "product": product, "provider": provider, "version": version,
        "commit": commit, "tree": tree, "archive": stem + ".zip",
        "excluded_file_count": omitted,
        "files": [{key: value for key, value in item.items() if key != "data"} for item in files],
    }
    encoded = (json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".release-", dir=output) as temporary:
        temporary = Path(temporary)
        archive = temporary / (stem + ".zip")
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zipped:
            for item in files:
                info = zipfile.ZipInfo(stem + "/" + item["path"], date_time=STAMP)
                info.create_system = 3
                info.external_attr = (stat.S_IFREG | int(item["mode"][-3:], 8)) << 16
                info.compress_type = zipfile.ZIP_STORED
                zipped.writestr(info, item["data"])
        manifest_path = temporary / (stem + ".manifest.json")
        manifest_path.write_bytes(encoded)
        checksums = temporary / "SHA256SUMS"
        checksums.write_text("".join(hashlib.sha256(path.read_bytes()).hexdigest() + "  " + path.name + "\n"
                                     for path in sorted((archive, manifest_path))), encoding="ascii")
        # Ignore generated output only through the repository's own ignore rules.
        # The source and commit must still be clean before publishing artifacts.
        clean(root, commit)
        for path in (archive, manifest_path, checksums):
            os.replace(path, output / path.name)
    return output / archive.name, output / manifest_path.name, output / checksums.name


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("dist"),
                        help="Artifact directory; defaults to the ignored dist directory.")
    args = parser.parse_args(argv)
    root = Path(__file__).resolve().parents[1]
    output = args.output if args.output.is_absolute() else root / args.output
    try:
        paths = build(root, output)
    except (ReleaseError, OSError) as exc:
        parser.exit(1, "Release build refused: " + str(exc) + "\n")
    for path in paths:
        print(path)


if __name__ == "__main__":
    main()

