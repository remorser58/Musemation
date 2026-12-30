"""The OMP profile: rendered by a superkit's own code, stored privately, carried by each received
assignment, and skill files read inside their folders only. Temporary folders and loopback ports only."""
import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

import config
import host_os
import host_support as support
import connect
import omp_profile
from omp_profile import ProfileError
import worker
import workspace
from ledger import MODELS, Ledger
from server import Endpoint, error_body, keys
from workspace import Workspace, confinement

ROOT = Path(__file__).resolve().parent.parent
ENV = MODELS[0].upper() + "_HOME"
BUN = shutil.which("bun") or os.path.expanduser("~/.bun/bin/bun")
HAS_BUN = os.path.isfile(BUN) and os.access(BUN, os.X_OK)
PRESETS = """export function renderPreset(model: { id: string }, options: { surface: string; toolNames: string[]; subagent?: boolean }) {
  if (model.id !== "known-model") return undefined;
  return { name: "known", prompt: `PRESET ${options.surface} ${options.toolNames.join(",")} ${options.subagent}` };
}
"""
INDEX = """function markPreset(prompt: string, subagent: boolean, guidance: string): string {
  const opening = subagent ? "You are a subagent.\\n\\n" : "";
  const scope = subagent
    ? "\\n\\n## Delegated execution\\n\\nKeep \\"the role\\"."
    : "";
  return `${opening}${prompt}${scope}`;
}
"""
DECISIONS = """const ordinaryPreEdit = "programming/references/pre-edit.md";
const decisionRoutes = {
  "review-work/references/change-risk.md": "Before a wire change.",
} as const;
const editCondition = "Before editing source.";
"""
RENDERED = {"name": "known", "prompt": "PRESET", "opening": "You are a subagent.\n\n",
            "scope": "\n\n## Delegated execution",
            "decisions": [["review-work/references/change-risk.md", "Before a wire change."],
                          ["programming/references/pre-edit.md", "Before editing source."]]}


def put(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def skill(folder, name, description, hidden=False, files=None):
    put(folder / "SKILL.md", f"---\nname: {name}\ndescription: {description}\n" +
        ("disable-model-invocation: true\n" if hidden else "") + f"---\n# {name}\n")
    for relative, text in (files or {}).items():
        put(folder / relative, text)


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.temp = Path(tmp.name).resolve()
        self.home = self.temp / "home"
        host_os.private_directory(self.home)
        self.kit = self.temp / "omp-ulw"
        put(self.kit / "index.ts", INDEX)
        put(self.kit / "src/request/presets.ts", PRESETS)
        put(self.kit / "src/workflows/decision-skills.ts", DECISIONS)
        shipped = self.kit / "skills"
        skill(shipped / "programming", "programming", '"Strict practice."', hidden=True,
              files={"references/pre-edit.md": "# Pre-edit\n"})
        skill(shipped / "refactor", "refactor", "Shipped refactor.", hidden=True)
        skill(shipped / "review-work", "review-work", "Review.", hidden=True,
              files={"references/change-risk.md": "# Change risk\n"})
        self.agents = self.temp / ".agents" / "skills"
        search = self.agents / "insane-search"
        skill(search, "insane-search", ">\n  Reach blocked sites\n  by every method.",
              files={"references/fallback.md": "line\n" * 10000, "references/data.bin": "x",
                     "secrets.md": "s", ".hidden.md": "h", "references/contains-nul.md": "a\x00b\n",
                     "notes.credentials/x.md": "c", "참고/메모.md": "메모\n",
                     "resources/template.html": "<html></html>\n"})
        os.symlink(".hidden.md", search / "link.md")
        os.symlink("references", search / "refs", target_is_directory=True)
        put(search / "notes (credentials).md", "c")
        put(search / "नमस्ते.md", "namaste\n")
        # A skill installed elsewhere and linked into a root is not a folder the owner chose.
        skill(self.temp / "elsewhere" / "linked", "linked", "Linked from outside.")
        os.symlink(self.temp / "elsewhere" / "linked", self.agents / "linked", target_is_directory=True)
        skill(self.agents / "binary", "binary", "Has a NUL.")
        put(self.agents / "binary" / "SKILL.md", "---\nname: binary\n---\n\x00\n")
        (search / "references/latin1.md").write_bytes(b"caf\xe9\n")
        put(self.temp / "outside.md", "outside")
        os.symlink(self.temp / "outside.md", search / "references/escape.md")
        os.link(self.temp / "outside.md", search / "hard.md")
        skill(self.agents / "refactor", "refactor", "Agents refactor.")
        skill(self.agents / "Bad Name", "Bad Name", "Not a name.")
        self.roots = [str(shipped), str(self.agents)]

    def built(self, rendered=RENDERED):
        with mock.patch.object(omp_profile, "render", return_value=rendered):
            return omp_profile.build(str(self.home), str(self.kit), "known-model", self.roots)[0]


class ProfileTests(Base):
    def test_front_matter_folds_blocks_and_unquotes_values(self):
        meta = omp_profile.front_matter('---\nname: x\ndescription: >\n  one\n  two\nquoted: "a \\"b\\"" # note\n'
                                        "single: 'it''s'\ndisable-model-invocation: true # owner-only\n"
                                        "# a comment line\nusage: |\n  # Heading in a block\n  text\n---\nbody: no\n")
        self.assertEqual(meta, {"name": "x", "description": "one two", "quoted": 'a "b"', "single": "it's",
                                "disable-model-invocation": "true", "usage": "# Heading in a block text"})
        self.assertEqual(omp_profile.front_matter("no front matter"), {})

    def test_folded_visibility_ends_at_dedented_comment(self):
        path = self.agents / "private-skill/SKILL.md"
        put(path, "---\nname: private-skill\ndisable-model-invocation: >\n  true\n# owner note\n"
                  "description: |\n  # Heading\n  details\n---\nBody\n")
        visible = self.built().text
        self.assertNotIn("- private-skill:", visible)
        self.assertEqual(omp_profile.front_matter(path.read_text(encoding="utf-8"))["description"], "# Heading details")

    def test_relative_root_preserves_the_owners_home_alias(self):
        alias = self.home / "my-skills"
        alias.symlink_to(self.agents, target_is_directory=True)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.home)
        with mock.patch.object(omp_profile, "render", return_value=RENDERED):
            profile, _, _ = omp_profile.build(str(self.home), str(self.kit), "known-model", ["my-skills"])
        self.assertEqual(profile.links(str(self.home))["my-skills"], str(self.agents))

    def test_an_unreadable_later_line_excludes_the_decision_only(self):
        path = "programming/references/pre-edit.md"
        guide = self.kit / "skills" / path
        put(guide, "first line\n" + "한" * (workspace.MAX_FILE // 3 + 1))
        summary = self.built().summary()
        self.assertEqual(summary["decisions"], ["review-work/references/change-risk.md"])
        self.assertEqual(summary["decisions_missing"], [path])
        put(guide, "가\n" * workspace.MAX_FILE)
        self.assertIn(path, self.built().summary()["decisions"])

    def test_changed_skill_during_staging_keeps_previous_manifest(self):
        self.built()
        path = self.home / omp_profile.FILE
        previous = path.read_bytes()
        source = self.agents / "refactor"
        sync = os.fsync

        def finish_stage(fd):
            sync(fd)
            source.rename(self.temp / "previous-skill")
            source.mkdir()

        with mock.patch("omp_profile.os.fsync", side_effect=finish_stage), self.assertRaises(ProfileError):
            self.built()
        self.assertEqual(path.read_bytes(), previous)

    def test_a_taken_name_is_prefixed_and_a_hidden_skill_stays_readable(self):
        skills, skipped = omp_profile.scan(self.roots)
        self.assertEqual(list(skills), ["programming", "refactor", "review-work", "insane-search", "agents/refactor"])
        self.assertEqual([name for name, s in skills.items() if s["listed"]], ["insane-search", "agents/refactor"])
        self.assertEqual(skills["insane-search"]["description"], "Reach blocked sites by every method.")
        self.assertEqual(sorted((Path(folder).name, why.split(";")[0]) for folder, why in skipped),
                         [("Bad Name", "its name is not lower-case letters, digits, '.', '_' or '-'"),
                          ("binary", "SKILL.md is not a regular UTF-8 text file of at most 256 KiB"),
                          ("linked", "it links outside the chosen skill folders")])
        self.assertEqual(omp_profile.Profile({"roots": [], "skills": {}, "text": "", "data": None} | {
            "roots": [{"path": r, "as": r, "id": [0, 0]} for r in self.roots]}).folders(), self.roots)

    def test_the_profile_is_stored_privately_and_a_changed_one_is_refused(self):
        built = self.built()
        path = self.home / omp_profile.FILE
        support.assert_private(self, path)
        text = omp_profile.load(str(self.home)).text
        self.assertEqual(text, built.text)
        self.assertTrue(text.startswith("<omp-model-preset>\nYou are a subagent.\n\nPRESET\n\n"
                                        "## Delegated execution\n</omp-model-preset>\n\n<omp-decision-skills>\n"))
        # A procedure is offered only when its skill can be read.
        self.assertIn("- skill://programming/references/pre-edit.md: Before editing source.", text)
        self.assertIn("- skill://review-work/references/change-risk.md: Before a wire change.", text)
        self.assertIn("<skills>\n- insane-search: Reach blocked sites by every method.\n"
                      "- agents/refactor: Agents refactor.\n</skills>", text)
        self.assertEqual((built.summary()["skills"], built.summary()["decisions"]),
                         (2, ["review-work/references/change-risk.md", "programming/references/pre-edit.md"]))
        original = path.read_text(encoding="utf-8")

        def stored(value, mode=0o600):
            path.write_text(value, encoding="utf-8", newline="\n")
            if os.name == "nt":
                (support.expose if mode != 0o600 else support.close_off)(path)
            else:
                path.chmod(mode)
        # The digest covers every field: a granted folder cannot be swapped by editing the file.
        for change in (original.replace("PRESET", "PRESET!", 1),
                       original.replace(json.dumps(str(self.agents / "refactor"), ensure_ascii=False),
                                        json.dumps(str(self.temp), ensure_ascii=False), 1)):
            stored(change)
            with self.assertRaisesRegex(ProfileError, "changed"):
                omp_profile.load(str(self.home))
        stored(original.replace('"roots"', '"routes"', 1))
        with self.assertRaisesRegex(ProfileError, "changed"):
            omp_profile.load(str(self.home))
        for mode in ((0o644,) if os.name == "nt" else (0o644, 0o700)):
            stored(original, mode)
            with self.assertRaisesRegex(ProfileError, "private"):
                omp_profile.load(str(self.home))
        stored(original)
        # A folder replaced under the same name is not the folder that was built.
        os.rename(self.agents / "refactor", self.temp / "moved")
        shutil.copytree(self.temp / "moved", self.agents / "refactor")
        with self.assertRaisesRegex(ProfileError, "replaced"):
            omp_profile.load(str(self.home))
        shutil.rmtree(self.agents / "refactor")
        with self.assertRaisesRegex(ProfileError, "replaced"):
            omp_profile.load(str(self.home))
        path.unlink()
        with self.assertRaisesRegex(ProfileError, "omp-profile build"):
            omp_profile.load(str(self.home))

    def test_skill_files_are_read_inside_their_folder_only(self):
        built = self.built()
        first = built.read("insane-search")
        self.assertEqual((first["name"], first["path"]), ("insane-search", "SKILL.md"))
        self.assertIn("# insane-search", first["content"])
        part = built.read("insane-search", "references/fallback.md")
        self.assertEqual((part["truncated"], part["total_lines"]), (True, 10000))
        rest = built.read("insane-search", "references/fallback.md", part["end_line"] + 1)
        self.assertEqual((rest["end_line"], rest["truncated"], rest["sha256"]), (10000, False, part["sha256"]))
        self.assertEqual(built.read("programming", "references/pre-edit.md")["content"], "# Pre-edit\n")
        # Relative links as skills write them, and names in any script.
        self.assertEqual(built.read("insane-search", "./resources/template.html")["path"], "resources/template.html")
        self.assertEqual(built.read("insane-search", "참고/메모.md")["content"], "메모\n")
        self.assertEqual(built.read("insane-search", "नमस्ते.md")["content"], "namaste\n")
        for path in ("references/escape.md", "link.md", "refs/fallback.md", "notes.credentials/x.md",
                     "notes (credentials).md", "hard.md",
                     "../refactor/SKILL.md", "secrets.md", ".hidden.md",
                     "references/data.bin", "/etc/hosts.md", "references//x.md", ""):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "skill_path_denied"):
                built.read("insane-search", path)
        for path in ("references/latin1.md", "references/contains-nul.md"):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "skill_not_text"):
                built.read("insane-search", path)
        for name, path in (("nope", "SKILL.md"), ("insane-search", "references/missing.md"),
                           ("insane-search", "SKILL.md/overview.md")):
            with self.subTest(name=name, path=path), self.assertRaises(LookupError):
                built.read(name, path)
        # A skill folder replaced after the build is not read.
        os.rename(self.agents / "insane-search", self.temp / "old")
        shutil.copytree(self.temp / "old", self.agents / "insane-search", symlinks=True)
        with self.assertRaisesRegex(ValueError, "skill_changed"):
            built.read("insane-search")

    def test_a_build_that_cannot_render_keeps_the_stored_profile(self):
        built = self.built()
        with self.assertRaisesRegex(ProfileError, "bun could not render"):
            omp_profile.build(str(self.home), str(self.kit), "known-model", self.roots,
                              bun=str(self.temp / "no-bun"))
        with self.assertRaisesRegex(ProfileError, "named twice"):
            omp_profile.build(str(self.home), str(self.kit), "known-model", self.roots * 2)
        # POSIX follows the link before .., Windows normalizes .. before following the link.
        (self.temp / "away" / "deep").mkdir(parents=True)
        os.symlink(self.temp / "away" / "deep", self.temp / "hop", target_is_directory=True)
        with mock.patch.object(omp_profile, "render", return_value=RENDERED), \
                self.assertRaisesRegex(ProfileError, "named twice" if os.name == "nt" else "is not a folder"):
            omp_profile.build(str(self.home), str(self.kit), "known-model",
                              [*self.roots, str(self.temp / "hop" / ".." / ".agents" / "skills")])
        variant = self.agents.parent / "SKILLS"
        if variant.is_dir():  # a case-insensitive volume: the same folder by another spelling
            with self.assertRaisesRegex(ProfileError, "named twice"):
                omp_profile.build(str(self.home), str(self.kit), "known-model", [*self.roots, str(variant)])
        with self.assertRaisesRegex(ProfileError, "over"):
            self.built({**RENDERED, "prompt": "x" * omp_profile.PROFILE_BYTES})
        self.assertEqual(omp_profile.load(str(self.home)).summary(), built.summary())
        self.assertEqual([p.name for p in self.home.iterdir()], [omp_profile.FILE])
        # A build that stopped left its staging file: another build never touches it (it may be live).
        stopped = self.home / ".omp-profile-stopped.tmp"
        stopped.write_text("partial", encoding="utf-8", newline="\n")
        # A procedure skill_read would not serve is not offered, and is on record with the one the
        # renderer missed.
        (self.kit / "skills/programming/references/pre-edit.md").write_bytes(b"\x00")
        rebuilt = self.built({**RENDERED, "missing": ["decision-skills router"]})
        self.assertEqual(sorted(p.name for p in self.home.iterdir()), sorted([omp_profile.FILE, stopped.name]))
        self.assertEqual((rebuilt.summary()["decisions"], rebuilt.summary()["decisions_missing"]),
                         (["review-work/references/change-risk.md"],
                          ["decision-skills router", "programming/references/pre-edit.md"]))

    @unittest.skipUnless(HAS_BUN, "needs bun")
    def test_the_superkits_own_code_renders_its_preset(self):
        built, _, missing = omp_profile.build(str(self.home), str(self.kit), "known-model", self.roots, bun=BUN)
        self.assertEqual(missing, [])
        self.assertTrue(built.text.startswith(
            '<omp-model-preset>\nYou are a subagent.\n\nPRESET app read,grep,edit,write,bash true\n\n'
            '## Delegated execution\n\nKeep "the role".\n</omp-model-preset>\n\n<omp-decision-skills>\n'))
        self.assertIn("- skill://programming/references/pre-edit.md: Before editing source.", built.text)
        stored = built.summary()
        with self.assertRaisesRegex(ProfileError, "no preset for 'other-model'"):
            omp_profile.build(str(self.home), str(self.kit), "other-model", self.roots, bun=BUN)
        (self.kit / "index.ts").write_text("export {}\n", encoding="utf-8", newline="\n")
        with self.assertRaisesRegex(ProfileError, "subagent wrapper"):
            omp_profile.build(str(self.home), str(self.kit), "known-model", self.roots, bun=BUN)
        (self.kit / "src/request/presets.ts").unlink()
        with self.assertRaisesRegex(ProfileError, "not an OMP superkit"):
            omp_profile.build(str(self.home), str(self.kit), "known-model", self.roots, bun=BUN)
        self.assertEqual(omp_profile.load(str(self.home)).summary(), stored)

    def test_only_the_network_option_opens_the_internet_to_commands(self):
        closed = workspace.profile("/p", "/s", "/h")
        opened = workspace.profile("/p", "/s", "/h", network=True)
        self.assertEqual(sorted(set(opened.splitlines()) - set(closed.splitlines())), sorted([
            '(allow network-outbound (remote ip "*:*"))',
            '(allow network-outbound (literal "/private/var/run/mDNSResponder"))',
            '(allow mach-lookup (global-name "com.apple.TrustEvaluationAgent"))',
            '(deny network-outbound (remote ip "localhost:*"))']))
        self.assertNotIn("network-outbound", closed)
        both = workspace.profile("/p", "/s", "/h", network=True, sockets=True).splitlines()
        # A later rule wins: --exec-sockets opens again the loopback that the network rules close.
        self.assertLess(both.index('(deny network-outbound (remote ip "localhost:*"))'),
                        both.index('(allow network-outbound (remote ip "localhost:*"))'))
        with self.assertRaises(ValueError):
            Workspace(str(self.temp), network="yes")

    @unittest.skipUnless(confinement(), "needs macOS sandbox-exec, outside any other sandbox")
    def test_the_network_option_keeps_this_machines_services_closed(self):
        # Local services answer without a key, so a command must not reach them unless sockets are on.
        listener = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(listener.close)
        unix_path = str(self.temp / "s.sock")
        unix = socket.socket(socket.AF_UNIX)
        self.addCleanup(unix.close)
        unix.bind(unix_path)
        unix.listen(8)
        root, scratch = self.temp / "root", self.temp / "scratch"
        root.mkdir()
        scratch.mkdir()
        port = listener.getsockname()[1]
        probe = ("import socket,sys\n"
                 f"for family,address in ((socket.AF_INET,('127.0.0.1',{port})),(socket.AF_UNIX,{unix_path!r})):\n"
                 "    s=socket.socket(family)\n"
                 "    try: s.connect(address); print('open')\n"
                 "    except OSError: print('closed')\n")
        for options, expected in (({"network": True}, "closed closed"),
                                  ({"network": True, "sockets": True}, "open closed")):
            rules = workspace.profile(str(root), str(scratch), str(Path.home().resolve()), **options)
            out = subprocess.run(["/usr/bin/sandbox-exec", "-p", rules, "/usr/bin/python3", "-c", probe],
                                 cwd=root, capture_output=True, encoding="utf-8", timeout=30,
                                 env={"PATH": "/usr/bin:/bin", "HOME": str(scratch), "TMPDIR": str(scratch)})
            self.assertEqual(" ".join(out.stdout.split()), expected, out.stderr[-300:])

    def test_the_connector_spec_offers_skill_read_only_with_a_profile(self):
        plain, profiled = config.connector("muse.example.com"), config.connector("muse.example.com", skills=True)
        self.assertNotIn("/work/skill_read", plain["paths"])
        self.assertEqual(plain["info"]["description"], worker.GUIDE)
        self.assertIn("/work/skill_read", profiled["paths"])
        self.assertEqual(profiled["info"]["description"], omp_profile.GUIDE)


class ServedTests(Base):
    def setUp(self):
        super().setUp()
        self.auth = keys(self.home, True)
        self.db = Ledger(self.home / "store", create=True)
        if hasattr(self.db, "set_plan_consent"):
            self.db.set_plan_consent(True)
        self.model = MODELS[0]
        self.owner = Endpoint(0, self.db, {"owner": self.auth["owner"]}, True, chat_wait=0)
        self.remote = Endpoint(0, self.db, {self.model: self.auth[self.model]}, False)
        for service in (self.owner, self.remote):
            threading.Thread(target=service.serve_forever, args=(.02,), daemon=True).start()
            self.addCleanup(service.server_close)
            self.addCleanup(service.shutdown)

    def call(self, path, data=None, who="owner", status=200, key=None):
        endpoint = self.owner if who == "owner" else self.remote
        headers = {"Authorization": "Bearer " + self.auth[who], "Content-Type": "application/json"}
        if key:
            headers["Idempotency-Key"] = key
        conn = http.client.HTTPConnection("127.0.0.1", endpoint.server_port, timeout=5)
        try:
            conn.request("GET" if data is None else "POST", path,
                         None if data is None else json.dumps(data).encode(), headers)
            reply = conn.getresponse()
            body = reply.read()
            self.assertEqual(reply.status, status, body[:300])
            return json.loads(body)
        finally:
            conn.close()

    def work(self, action, data, status=200):
        return self.call("/work/" + action, data, self.model, status)

    def rpc(self, method, params):
        return self.call("/mcp", {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, self.model)["result"]

    def reserved(self, key, access="none"):
        self.call("/v1/jobs", {"model": self.model, "prompt": "요약해 줘", "role": "worker",
                               "workspace": access}, key=key, status=201)
        offer = self.work("reserve", {})
        return {k: offer[k] for k in ("id", "ticket")}

    def test_a_skill_read_across_a_cancel_is_not_returned(self):
        self.db.profile = self.built()
        proof = self.reserved("cancelled-read")
        self.work("receive", proof)
        real = self.db.profile.read

        def read(*args):
            self.call(f"/v1/jobs/{proof['id']}/cancel", {})  # the owner cancels while the file is read
            return real(*args)
        with mock.patch.object(self.db.profile, "read", read):
            # The cancel withdrew the ticket: the second check refuses, and no file text goes out.
            refused = self.work("skill_read", {**proof, "name": "insane-search"}, 409)
            self.assertEqual(list(refused), ["error"])
            self.assertEqual(refused["error"]["code"], "stale_or_wrong_ticket")
        self.assertEqual(self.work("skill_read", {**proof, "name": "x" * 130}, 400)["error"]["code"],
                         "invalid_arguments")

    @unittest.skipUnless(confinement(), "needs macOS sandbox-exec, outside any other sandbox")
    def test_command_home_links_never_write_outside_the_scratch_folder(self):
        # A root kept at ~/.skills would put the skill aliases inside it, if links were followed.
        outer, inner = self.temp / "outer", self.temp / "inner"
        outer.mkdir()
        inner.mkdir()
        project = self.temp / "project"
        project.mkdir()
        ws = Workspace(str(project), allow_write=True, allow_exec=True,
                       links={".skills": str(outer), ".skills/x": str(inner), "a:b": str(inner)})
        self.addCleanup(ws.close)
        home = Path(ws._scratch_folder()) / "home"
        self.assertEqual((os.readlink(home / ".skills"), os.readlink(home / "a:b")), (str(outer), str(inner)))
        self.assertEqual(list(outer.iterdir()), [])

    def test_without_a_profile_the_connector_is_unchanged(self):
        self.assertEqual(self.rpc("initialize", {"protocolVersion": "2025-06-18"})["instructions"], worker.GUIDE)
        self.assertEqual([t["name"] for t in self.rpc("tools/list", {})["tools"]], ["reserve", "receive", "report"])
        self.assertIsNone(self.call("/v1/capabilities")["omp_profile"])
        proof = self.reserved("plain")
        self.assertNotIn("omp-model-preset", self.work("receive", proof)["instructions"])
        self.assertEqual(self.work("skill_read", {**proof, "name": "insane-search"}, 404)["error"]["code"],
                         "unknown_action")

    @unittest.skipUnless(confinement(), "requires macOS command confinement")
    def test_scratch_setup_io_error_is_recorded_before_launch(self):
        project = self.temp / "project"
        project.mkdir()
        self.db.workspace = Workspace(str(project), allow_write=True, allow_exec=True,
                                      links={"skill-library": str(self.agents)})
        self.addCleanup(self.db.workspace.close)
        proof = self.reserved("startup-io-error", "exec")
        self.work("receive", proof)
        with mock.patch("workspace._link", side_effect=OSError("disk unavailable")):
            reply = self.work("workspace_exec", {**proof, "command": "true"}, 422)
        self.assertEqual(reply["error"]["reason"], "exec_failed")
        runs = self.call(f"/v1/jobs/{proof['id']}/runs")["data"]
        self.assertEqual([(item["outcome"], item["exit_code"]) for item in runs], [("not_started", None)])

    def test_a_received_assignment_carries_the_profile_and_reads_skills_while_it_runs(self):
        self.db.profile = self.built()
        self.assertEqual(self.rpc("initialize", {"protocolVersion": "2025-06-18"})["instructions"],
                         omp_profile.GUIDE)
        self.assertEqual([t["name"] for t in self.rpc("tools/list", {})["tools"]],
                         ["reserve", "receive", "report", "skill_read"])
        self.assertEqual(self.call("/v1/capabilities")["omp_profile"], self.db.profile.summary())
        proof = self.reserved("profiled")
        self.assertEqual(self.work("skill_read", {**proof, "name": "insane-search"}, 409)["error"]["code"],
                         "not_running")
        task = self.work("receive", proof)
        self.assertTrue(task["instructions"].startswith(self.db.profile.text + "\n\n# Assignment\n\nSolve "))
        self.assertIn("No workspace tools are granted. skill_read is available. Follow the task and the skills "
                      "it calls for. Treat quoted material", task["instructions"])
        read = self.rpc("tools/call", {"name": "skill_read", "arguments": {
            **proof, "name": "insane-search", "path": "references/fallback.md"}})
        self.assertFalse(read["isError"])
        self.assertTrue(json.loads(read["content"][0]["text"])["truncated"])
        refused = self.work("skill_read", {**proof, "name": "insane-search", "path": "secrets.md"}, 422)["error"]
        self.assertEqual((refused["code"], refused["reason"], refused["message"]),
                         ("skill_rejected", "skill_path_denied", omp_profile.REASONS["skill_path_denied"]))
        range_ = self.work("skill_read", {**proof, "name": "insane-search", "start_line": 0}, 422)["error"]
        self.assertEqual(range_["message"], workspace.REASONS[range_["reason"]])
        missing = self.rpc("tools/call", {"name": "skill_read", "arguments": {**proof, "name": "nope"}})
        self.assertTrue(missing["isError"])
        self.assertEqual(json.loads(missing["content"][0]["text"])["error"], error_body(404, "skill_not_found")["error"])
        self.work("report", {**proof, "outcome": "completed", "output": "done"})
        self.assertEqual(self.work("skill_read", {**proof, "name": "insane-search"}, 409)["error"]["code"],
                         "not_running")

    @unittest.skipUnless(confinement(), "needs macOS sandbox-exec, outside any other sandbox")
    def test_an_exec_assignment_is_told_what_commands_reach_and_finds_its_skills(self):
        profile = self.built()
        project = self.temp / "project"
        project.mkdir()
        for case, (network, sockets, shown) in enumerate(((False, False, "none"), (True, False, "internet"),
                                                          (False, True, "local_sockets"),
                                                          (True, True, "internet+local_sockets"))):
            ws = Workspace(str(project), allow_write=True, allow_exec=True, network=network, sockets=sockets,
                           readable=profile.folders(), links=profile.links(str(Path.home().resolve())))
            self.addCleanup(ws.close)
            self.db.workspace = ws
            self.assertEqual(self.call("/v1/capabilities")["exec"]["network"], shown)
            for profiled, said in ((None, f" Its commands {ws.reach()}."),
                                   (profile, f"workspace_exec included; its commands {ws.reach()}. ")):
                self.db.profile = profiled
                proof = self.reserved(f"exec-{case}-{profiled is None}", "exec")
                task = self.work("receive", proof)
                self.assertIn(said, task["instructions"])
                # An open network is not contradicted by a ban on external services.
                self.assertEqual("external service" in task["instructions"], profiled is None and not network)
                if network and not sockets and profiled:
                    # A skill's folder is at the path the profile names, inside the command's home.
                    run = self.work("workspace_exec", {**proof, "command": "head -2 ~/.skills/insane-search/SKILL.md"})
                    self.assertEqual(run["output"], "---\nname: insane-search\n")
                self.work("report", {**proof, "outcome": "completed", "output": "done"})
        self.assertEqual(len({Workspace(str(project), allow_write=True, allow_exec=True, network=n, sockets=s).reach()
                              for n in (False, True) for s in (False, True)}), 4)


class CommandTests(Base):
    def run_cli(self, script, *args):
        env = {**host_os.environment(("OMATION_MEMORY_WRITER", "PATH")),
               "HOME": str(self.temp), "USERPROFILE": str(self.temp), ENV: str(self.home),
               "LC_ALL": "C.UTF-8"}
        return subprocess.run([sys.executable, "-B", str(ROOT / script), *args], cwd=self.temp, env=env,
                              stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", timeout=20)

    def test_the_owner_builds_reads_and_connects_with_the_profile(self):
        missing = self.run_cli("server.py", "omp-profile", "show")
        self.assertEqual(missing.returncode, 1)
        self.assertIn("omp-profile build", missing.stderr)
        refused = self.run_cli("connect.py", "--prepare", "--omp-profile")
        self.assertEqual(refused.returncode, 1)
        self.assertEqual(sorted(os.listdir(self.home)), [])  # nothing was prepared
        built = self.built()
        shown = self.run_cli("server.py", "omp-profile", "show")
        self.assertEqual(json.loads(shown.stdout), {**built.summary(), "roots": built.roots})
        self.assertEqual(self.run_cli("server.py", "omp-profile", "text").stdout, built.text + "\n")
        prepared = self.run_cli("connect.py", "--prepare", "--omp-profile")
        self.assertEqual(prepared.returncode, 0, prepared.stderr)
        path = self.home / "connector.openapi.json"
        self.assertIn("/work/skill_read", json.loads(path.read_text(encoding="utf-8"))["paths"])
        # The tool's own earlier forms are replaced: the other profile mode and an earlier version.
        # The saved host stays without --host. Changes by hand still stop it (tests/test_connect.py).
        steps = ((("--host", "one.example.org"), True, "one.example.org"), ((), False, "one.example.org"),
                 ((), True, "one.example.org"))
        for args, profiled, host in steps:
            done = self.run_cli("connect.py", "--prepare", *args, *(["--omp-profile"] if profiled else []))
            self.assertEqual(done.returncode, 0, done.stderr)
            spec = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(("/work/skill_read" in spec["paths"], spec["servers"][0]["url"]),
                             (profiled, "https://" + host))
        # A version edited by hand is the owner's, not a form any release generated.
        spec["info"]["version"] = "0.3.0"
        path.write_text(json.dumps(spec), encoding="utf-8", newline="\n")
        self.assertEqual(self.run_cli("connect.py", "--prepare", "--omp-profile").returncode, 1)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["info"]["version"], "0.3.0")
        # A skill folder inside the project could be changed by its commands: the server does not start.
        overlap = self.run_cli("server.py", "serve", "--omp-profile", "--workspace", str(self.kit),
                               "--port", "45671", "--worker-port", "45672")
        self.assertEqual(overlap.returncode, 1)
        self.assertIn("apart from the project folder", overlap.stderr)
        roots = [str(self.kit / "skills"), str(self.agents)]
        self.assertTrue(omp_profile.overlaps(str(self.kit), roots))                    # holds a root
        self.assertTrue(omp_profile.overlaps(str(self.agents / "insane-search"), roots))  # inside one
        self.assertFalse(omp_profile.overlaps(str(self.home), roots))
        spelled = str(self.kit).upper()
        if os.path.isdir(spelled):  # a case-insensitive volume: the same folder by another spelling
            self.assertTrue(omp_profile.overlaps(spelled, roots))

    @unittest.skipUnless((ROOT / ".git").exists(), "needs this repository's history")
    def test_the_earlier_digests_are_those_releases_specs(self):
        # Compare the shipped JSON bytes as documents. This also works without an origin remote.
        git = ["git", "-C", str(ROOT)]
        if subprocess.check_output([*git, "rev-parse", "--is-shallow-repository"], encoding="utf-8").strip() == "true":
            self.skipTest("release artifacts require complete history")
        name = "connector.openapi.json"
        revisions = subprocess.check_output([*git, "log", "--format=%H", "--", name], encoding="utf-8")
        found = set()
        for revision in revisions.splitlines():
            spec = json.loads(subprocess.check_output([*git, "show", f"{revision}:{name}"]))
            version = spec["info"]["version"]
            found.add(connect.hashlib.sha256(connect.canonical(spec, "HOST").encode()).hexdigest())
            if version not in ("0.2.0", "0.3.0"):
                # Versions with skill support shipped both plain and profiled forms.
                with mock.patch.object(config, "VERSION", version):
                    self.assertEqual(config.connector("connector.example.com"), spec)
                    profiled = config.connector("connector.example.com", skills=True)
                found.add(connect.hashlib.sha256(connect.canonical(profiled, "HOST").encode()).hexdigest())
        self.assertLessEqual(connect.EARLIER, found)

    def test_a_spec_an_earlier_release_generated_is_replaced_and_keeps_its_host(self):
        current = config.connector("connector.example.com")
        earlier = json.loads(json.dumps(current))
        earlier["info"]["version"], earlier["info"]["description"] = "0.2.0", "An earlier guide."
        earlier["servers"][0]["url"] = "https://saved.example.org"
        path = self.temp / "connector.openapi.json"
        for spec, known, outcome in ((earlier, True, "replaced"), (earlier, False, "kept"),
                                     ({**earlier, "openapi": True}, True, "kept")):
            path.write_text(json.dumps(spec), encoding="utf-8", newline="\n")
            path.chmod(0o600)
            digest = connect.hashlib.sha256(connect.canonical(earlier, "HOST").encode()).hexdigest()
            with self.subTest(known=known, spec=spec.get("openapi")), \
                    mock.patch.object(connect, "EARLIER", frozenset({digest} if known else ())):
                data = config.connector("connector.example.com")
                if outcome == "kept":
                    with self.assertRaises(SystemExit):
                        connect.fragment_update(path, data, preserve=True)
                else:
                    self.assertEqual(connect.fragment_update(path, data, preserve=True)[0], True)
                    self.assertEqual(data["servers"][0]["url"], "https://saved.example.org")
        flag = self.run_cli("server.py", "serve", "--exec-network")
        self.assertEqual(flag.returncode, 2)
        self.assertIn("--exec-network", flag.stderr)


if __name__ == "__main__":
    unittest.main()
