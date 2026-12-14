# Musemation (Muse2api) — Project overview

**English** | [日本語](README.ja.md) | [한국어](README.ko.md) | [简体中文](README.zh-CN.md)

This page is a project overview, not a complete translation. Follow the linked primary documentation (`README.md`, `API.md`, and `OPERATIONS.md`) for detailed commands and current behavior.

Musemation (Muse2api, also known in Korean as `뮺동화`, `뮺쫀쿠`, or `뮺2api`) is a zero-dependency Python gateway for Meta Muse that provides a local OpenAI-compatible HTTP API, CLI, and stdio MCP server on macOS and Linux.

## What it provides

- **Muse2api local HTTP gateway (`python3 muse2api.py`)**: Serves loopback `/v1/models`, `/v1/chat/completions`, and `/v1/responses` on `http://127.0.0.1:8089/v1` with model IDs `muse2api` and `musemation`, backed by isolated per-account browser pools.
- **Connector, CLI, and stdio MCP (`client.py`)**: Supports multi-worker connector dispatch, local stdio MCP integration, bounded workspace read/search/edit/command tools ([WORKSPACE.md](../../WORKSPACE.md)), and an optional paired Linux device path (`--backend gadget`).

## Getting started

Requires Python 3.10+ on macOS or Linux (no external Python server packages required), plus Node.js 22+ and Chrome or Chromium for browser mode. Run `python3 muse2api.py` from the repository root for interactive setup, or use `python3 -B muse2api.py setup`, `login`, and `serve` for automation. Local owner requests authenticate with the generated bearer token at `~/.musemation/owner.key`.

## Support and limits

- Supports macOS and Linux only (Windows is not supported).
- Browser mode uses dedicated isolated profiles (without importing personal browser cookies) and routes requests exclusively to Meta Muse.
- Completed text replies are buffered and returned as JSON or SSE (not live token streaming). Tool calling, image inputs, token usage reporting, and server-chained `previous_response_id` are rejected up front.

## Frequently asked questions

### Does Muse2api work with standard OpenAI SDK clients?

Yes. Point any OpenAI-compatible client to `base_url="http://127.0.0.1:8089/v1"` with the key from `~/.musemation/owner.key` and model `muse2api` or `musemation`. The `openai` Python package is a client-only optional dependency.

### When should I use `muse2api.py` browser mode vs. connector / MCP mode?

Use browser mode (`python3 muse2api.py`) for direct OpenAI-compatible text requests over isolated browser profiles. Use `--backend connector` and `client.py` / stdio MCP when you need multi-worker connector dispatch, OMP profiles, or per-job bounded workspace grants.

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
