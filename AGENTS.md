# Musemation maintainers

- Python 3.10+ standard library on Linux or macOS. Run from this repository root.
- Run `python3 -B -m unittest discover -s tests -v` for the offline suite. The suites use temporary keys, synthetic replies and loopback ports. Keep external model calls, installs and live credentials out of tests.
- `server.py` isolates the owner and worker HTTP listeners. `ledger.py` holds the durable queue, dispatch and workspace authorization. `worker.py` serves the connector protocol. `client.py` serves CLI and local stdio MCP. `config.py` prints registration fragments.
- Route only to `musemation`. No other provider, billing API or automatic dispatch retry. Require a running ticket and explicit per-job grant for all connector file operations.
- Owner-facing errors carry `code`, `type` and a next-step `message` from `HINTS` in `server.py`. Add a hint with each new owner-facing code. Limits live as constants in `ledger.py`; `GET /v1/capabilities` reports those constants, never a copy. Bump `VERSION` there and the literal in `client.py` together.
- Regenerate the public example with `python3 -B config.py connector connector.example.com > connector.openapi.json` when tool contracts change. Never commit user keys, local state, deployment-specific config or private workspace data.
- The optional paired Linux path in `gadget.py` must never accept local workspace grants or retry a possibly sent turn.
