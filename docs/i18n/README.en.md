# Musemation (Muse2api) — Project overview

**English** | [日本語](README.ja.md) | [한국어](README.ko.md) | [简体中文](README.zh-CN.md)

This page is a project overview, not a complete translation. Follow the linked primary documentation (`README.md`, `API.md`, and `OPERATIONS.md`) for detailed commands and current behavior.

Musemation (Muse2api, also known in Korean as `뮺동화`, `뮺쫀쿠`, or `뮺2api`) is a Python gateway for Meta Muse that provides a local OpenAI-compatible HTTP API, CLI, and stdio MCP server on Windows, macOS and Linux.

## What it provides

- **Muse2api local HTTP gateway (`muse2api.py`)** — Serves `/v1/models`, `/v1/chat/completions`, and `/v1/responses` on `http://127.0.0.1:8089/v1` with model IDs `muse2api` and `musemation`, backed by isolated per-account browser pools.
- **Connector, CLI and stdio MCP (`client.py`)** — Dispatch jobs across multiple workers and grant access to [workspace tools](../../WORKSPACE.md) for reading, searching, editing and running confined commands.

## Getting started

Install Python 3.10+ on Windows, macOS or Linux. The server needs no third-party Python packages. Browser mode also requires Node.js 22+, even with Aside. For a dedicated browser profile, install Chrome or Chromium. On Windows you can also use Microsoft Edge.

**Windows** — Open PowerShell in the repository root or extracted release folder. The first line sets UTF-8 for native program pipelines in this session.

```powershell
$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
python --version
node --version
python muse2api.py
```

**macOS and Linux** — Run `python3 muse2api.py` in the same folder. For the commands below, use `python` on Windows and `python3` on macOS and Linux.

Follow the interactive prompts, or append each subcommand to `python muse2api.py` or `python3 muse2api.py` to skip the menu. Run `setup`, then `login`. Sign in on the official page and press Ctrl+C in the terminal to finish login. Start the server with `serve`.

The owner key is stored at `~/.musemation/owner.key`. Let the gateway create its private state directory outside the source tree. On Windows, the ACL for `$HOME\.musemation` limits access to your account, SYSTEM and Administrators. On macOS and Linux use `0700` for the directory and `0600` for the key.

**Optional CLI** — With the server running, open another PowerShell window in the same folder and set UTF-8 as above. This installs `muse.cmd` and runs it by the returned path.

```powershell
$launcher = (python -B muse2cli.py install-cli --json | ConvertFrom-Json).path
& $launcher status --json
```

On macOS and Linux, `python3 -B muse2cli.py install-cli --json` installs `~/.local/bin/muse` by default.

## Support and limits

- Connector file tools work on all three systems with a per-job grant. Confined command execution (`--allow-write --allow-exec`) is available only on macOS with a working sandbox.
- The optional `--backend gadget` requires a Linux device paired with the official SDK. It has no workspace access.
- Browser mode sends requests only to Meta Muse. Dedicated profiles are isolated and never import personal browser cookies. You can also use an existing Aside profile on Windows, macOS or Linux. Keep the profile window open and use `setup --aside-profile ID` with an ID from `aside host profiles`. Reusing an existing Chrome profile via `--chrome-profile` requires Apple Events on macOS.
- Completed replies are returned as JSON or buffered SSE. There is no live token streaming or usage count. Tool calls, image inputs and server-side chaining with `previous_response_id` are rejected before dispatch.

## Frequently asked questions

### Does Muse2api work with standard OpenAI SDK clients?

Yes. Point any OpenAI-compatible client to `base_url="http://127.0.0.1:8089/v1"` with the key from `~/.musemation/owner.key` and model `muse2api` or `musemation`. The `openai` Python package is a client-only optional dependency.

### When should I use `muse2api.py` browser mode vs. connector / MCP mode?

Use browser mode for direct OpenAI-compatible text requests over isolated profiles. Choose `--backend connector` for multiple connector workers. Use `server.py serve` with `--omp-profile` or `--workspace` when you need those features, and submit work via `client.py` or stdio MCP.

## Documentation & Related repositories

- [README](../../README.md)
- [API contract and client examples](../../API.md)
- [Operations (install, restart, recovery)](../../OPERATIONS.md)
- [Workspace tools and permission levels](../../WORKSPACE.md)
- [Third-party notices](../../THIRD_PARTY_NOTICES.md)
- [License](../../LICENSE)
- [Duetomation · Duet2api (듓동화)](https://github.com/remorser58/Duetomation) — Claude Duet gateway
- [Dotomation (닷동화)](https://github.com/remorser58/dotomation) — Dots agent coordination toolkit
- [Gemination (제미네이션)](https://github.com/remorser58/gemination) — Gemini Web and local MCP connector
