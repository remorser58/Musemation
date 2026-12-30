"""Offline tests for Musemation CLI-Anything (muse2cli.py)."""
from __future__ import annotations

import io
import os
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import client
import muse2cli

JOB = "af438842-cddf-4baf-b1d0-56e3b514d8c0"


class TtyStringIO(io.StringIO):
    def isatty(self) -> bool:
        return True


def run_cli(*args: str, stdin_text: str = "", tty: bool = False) -> tuple[int, str, str]:
    in_s = TtyStringIO(stdin_text) if tty else io.StringIO(stdin_text)
    out_s = io.StringIO()
    err_s = io.StringIO()
    code = muse2cli.main(list(args), in_stream=in_s, out_stream=out_s, err_stream=err_s)
    return code, out_s.getvalue(), err_s.getvalue()


class Muse2CliTests(unittest.TestCase):
    def test_empty_key_and_account_never_submit(self) -> None:
        for args in (
            ("ask", "--key", "", "check"),
            ("ask", "--account", "", "check"),
            ("ask", "--no-wait", "--key=", "check"),
            ("ask", "--account", "  ", "check"),
            ("repl", "--account="),
        ):
            with self.subTest(args=args), patch.object(
                client, "invoke", return_value={"id": JOB, "state": "completed", "output": "done"}
            ) as invoke:
                code, out, err = run_cli(*args, stdin_text="question\n/exit\n")
                invoke.assert_not_called()
                self.assertEqual((code, out), (2, ""))
                self.assertEqual(json.loads(err)["error"]["code"], "invalid_arguments")

    def test_only_omitted_key_and_account_get_defaults(self) -> None:
        with patch.object(client, "invoke", return_value={"id": JOB, "state": "queued"}) as invoke:
            self.assertEqual(run_cli("ask", "--no-wait", "check")[0], 0)
            submitted = invoke.call_args.args[1]
            self.assertRegex(submitted["key"], f"^{client.KEY}$")
            self.assertNotIn("account", submitted)
            self.assertEqual(run_cli("ask", "--no-wait", "--key", "a:1", "--account", "team", "check")[0], 0)
            submitted = invoke.call_args.args[1]
            self.assertEqual((submitted["key"], submitted["account"]), ("a:1", "team"))

    def test_no_args_non_tty_prints_help(self) -> None:
        code, out, err = run_cli()
        self.assertEqual((code, err), (0, ""))
        self.assertIn("ask", out)
        self.assertIn("install-cli", out)

    def test_ask_composes_stdin_and_file_and_polls_completion(self) -> None:
        calls: list[tuple[str, dict]] = []

        def fake_invoke(name: str, args: dict) -> dict:
            calls.append((name, dict(args)))
            if name == "musemation_submit":
                return {"id": JOB, "state": "queued"}
            return {"id": JOB, "state": "completed", "output": "뮤즈 완료"}

        with TemporaryDirectory() as tmp:
            doc = Path(tmp) / "spec.txt"
            doc.write_text("file body", encoding="utf-8")
            out_file = Path(tmp) / "reply.txt"
            with patch.object(muse2cli.client, "invoke", side_effect=fake_invoke):
                code, out, err = run_cli(
                    "ask",
                    "--json",
                    "--key",
                    "k1",
                    "--account",
                    "team",
                    "-f",
                    str(doc),
                    "-o",
                    str(out_file),
                    "리뷰해줘",
                    stdin_text="diff text",
                )
            saved_reply = out_file.read_text(encoding="utf-8")
        self.assertEqual((code, err), (0, ""))
        payload = json.loads(out)
        self.assertEqual(payload["output"], "뮤즈 완료")
        self.assertEqual(saved_reply, "뮤즈 완료\n")
        self.assertEqual([c[0] for c in calls], ["musemation_submit", "musemation_get"])
        submitted = calls[0][1]["prompt"]
        self.assertIn('<file path="', submitted)
        self.assertIn("<stdin>\ndiff text\n</stdin>", submitted)
        self.assertIn("리뷰해줘", submitted)
        self.assertEqual(calls[0][1]["account"], "team")

    def test_ask_no_wait_and_prompt_limit_and_semantic_exit_codes(self) -> None:
        with patch.object(
            muse2cli.client, "invoke", return_value={"id": JOB, "state": "queued"}
        ):
            code, out, _ = run_cli("ask", "--no-wait", "quick")
        self.assertEqual((code, out.strip()), (0, JOB))

        code, _, err = run_cli("ask", "x" * (client.MAX_PROMPT + 1))
        self.assertEqual(code, muse2cli.EXIT_USAGE)
        self.assertEqual(json.loads(err)["error"]["code"], "invalid_arguments")

        for state, err_code, expected_rc in (
            ("login_required", "login_required", muse2cli.EXIT_AUTH),
            ("quota_exhausted", "quota_exhausted", muse2cli.EXIT_QUOTA),
            ("blocked", "blocked", muse2cli.EXIT_APPROVAL),
            ("uncertain", "uncertain", muse2cli.EXIT_ERROR),
        ):
            with patch.object(
                muse2cli.client,
                "invoke",
                return_value={"id": JOB, "state": state, "error": err_code},
            ):
                code, _, _ = run_cli("ask", "check")
            self.assertEqual(code, expected_rc)

        with patch.object(
            muse2cli.client, "invoke", side_effect=client.ClientError("unauthorized", "bad key")
        ):
            code, _, _ = run_cli("quota")
        self.assertEqual(code, muse2cli.EXIT_AUTH)

    def test_status_accounts_pause_resume_and_repl(self) -> None:
        with patch.object(
            muse2cli.client, "status", return_value={"object": "musemation.capabilities", "version": "0.6.0"}
        ):
            code, out, _ = run_cli("status", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["version"], "0.6.0")

        with patch.object(muse2cli.client, "account_control", return_value={"account": "a", "paused": "manual"}):
            code, out, _ = run_cli("pause", "a", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["paused"], "manual")

        with patch.object(
            muse2cli.client,
            "invoke",
            return_value={"id": JOB, "state": "completed", "output": "REPL 답변"},
        ):
            code, out, _ = run_cli(
                stdin_text="/account team\n/role reviewer\n안녕\n/exit\n",
                tty=True,
            )
        self.assertEqual(code, 0)
        self.assertIn("account=team", out)
        self.assertIn("role=reviewer", out)
        self.assertIn("REPL 답변", out)

    def test_install_cli_and_uninstall(self) -> None:
        with TemporaryDirectory() as tmp:
            code, out, _ = run_cli("install-cli", "--bin-dir", tmp, "--json")
            self.assertEqual(code, 0)
            info = json.loads(out)
            shim = Path(tmp) / ("muse.cmd" if os.name == "nt" else "muse")
            self.assertTrue(shim.is_file())
            self.assertIn("muse2cli.py", shim.read_text(encoding="utf-8"))
            self.assertEqual(Path(info["path"]), shim.resolve())

            code, out, _ = run_cli("install-cli", "--bin-dir", tmp, "--uninstall", "--json")
            self.assertEqual(code, 0)
            self.assertTrue(json.loads(out)["removed"])
            self.assertFalse(shim.exists())


if __name__ == "__main__":
    unittest.main()
