"""Optional 2api product entry points and a local, authenticated discovery surface."""
import argparse
import http.client
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import time

from ledger import DEFAULT_ACCOUNT, MAX_ACCOUNTS, MODELS, VERSION, Problem, require, valid_account

MODEL = MODELS[0]
PRODUCT = "Duet2api" if MODEL == "duetomation" else "Muse2api"
ALIAS = PRODUCT.lower()
DEFAULT_PORT = 8087 if MODEL == "duetomation" else 8089
CONFIG_NAME = "api-product.json"


def normalize(data):
    """Aliases change the advertised name, never the destination or old request bytes."""
    if isinstance(data, dict) and isinstance(data.get("model"), str):
        if data["model"].casefold() == ALIAS:
            return {**data, "model": MODEL}
    return data


def capabilities(db):
    browser = db.routes[MODEL].startswith("browser:")
    return {
        "name": PRODUCT, "model_aliases": [ALIAS, MODEL],
        "endpoints": ["/v1/chat/completions", "/v1/responses", "/v1/models",
                      "/v1/readiness", "/v1/health"],
        "backend": "browser" if browser else db.routes[MODEL],
        "browser_binding": db.routes[MODEL].split(":", 1)[1] if browser else None,
        "browser_session": "dedicated_profile" if browser else None,
        "browser_accounts": list(db.worker_accounts(MODEL)) if browser else None,
        "account_header": "X-Worker-Account",
        "conversation_isolation": "dedicated_channel_with_history" if MODEL == "duetomation" and browser
                                   else "new_thread_or_gadget_session" if browser or db.routes[MODEL] == "gadget"
                                   else "connector_managed",
        "response_content": "text", "stream": "durably_completed_answer_in_sse",
        "native_tool_calls": False, "token_usage": None, "fallback": False,
        "responses": {"input": "text_or_transcript", "background": True,
                      "retrieve": True, "cancel": "background_only",
                      "previous_response_id": False, "store_false": False},
    }


def readiness(db):
    route = db.routes[MODEL]
    quota, accounts = db.dispatch_status(MODEL)
    eligible = {name for name, account in accounts.items() if not account["paused"]}
    observation = getattr(db, "_connection_status", None)
    seen = observation.snapshot(route, eligible=eligible) if observation else {}
    reply_seen = seen.get("reply_seen_at")
    if route.startswith("browser:"):
        profiles = {}
        for name, runner in db.browser_runners.items():
            status = runner.status()
            hold = quota["paused"] or accounts[name]["paused"]
            if hold:
                status.update(ready=False, code=hold)
            profiles[name] = status
        candidates = [s for name, s in profiles.items() if name in eligible]
        state = next((s for s in candidates if s["ready"]),
                     candidates[0] if candidates else profiles[DEFAULT_ACCOUNT]).copy()
        reply_seen = max((s["reply_seen_at"] for s in profiles.values() if s["reply_seen_at"] is not None),
                         default=reply_seen)
        state["browser_accounts"] = profiles
    else:
        ready = seen.get("worker_seen_at") is not None if route == "connector" else reply_seen is not None
        reason = "connector_requires_worker" if route == "connector" else "gadget_session_not_verified"
        state = {"ready": ready, "code": "ready" if ready else reason, "provider": MODEL, "transport": route}
    result = {"object": ALIAS + ".readiness", **state,
              "provider_live_verified": reply_seen is not None, "reply_seen_at": reply_seen}
    # Route holds include the provider's billing gate and take precedence over contact.
    if quota["paused"]:
        result.update(ready=False, code=quota["paused"])
    result["active_jobs"] = quota["active"]
    result["version"] = VERSION
    return result


def route(handler, data, *, failure, error_body):
    """Called only on the authenticated owner listener in explicit product mode."""
    path, method = handler.path, handler.command
    if method == "GET" and path == "/v1/models":
        handler.send(200, {"object": "list", "data": [
            {"id": name, "object": "model", "created": 0, "owned_by": "local"}
            for name in (ALIAS, MODEL)]})
        return True
    if method == "GET" and path.startswith("/v1/models/"):
        name = path.removeprefix("/v1/models/")
        require(name in (ALIAS, MODEL), "unknown_model", 404)
        handler.send(200, {"id": name, "object": "model", "created": 0, "owned_by": "local"})
        return True
    if method == "GET" and path == "/v1/health":
        handler.send(200, {"object": ALIAS + ".health", "status": "running",
                          "version": VERSION, "provider": MODEL})
        return True
    if method == "GET" and path == "/v1/readiness":
        result = readiness(handler.server.store)
        handler.send(200 if result["ready"] else 503, result)
        return True
    if path == "/v1/responses" or path.startswith("/v1/responses/"):
        import responses_api
        return responses_api.route(handler, data, failure=failure, error_body=error_body)
    return False


def chromium_path(value=None):
    if value:
        p = Path(value).expanduser()
        if not p.is_absolute() or not p.is_file() or not os.access(p, os.X_OK):
            raise SystemExit("Pass an absolute executable Chromium or Google Chrome path.")
        return str(p.resolve())
    candidates = [shutil.which(n) for n in ("chromium", "chromium-browser", "google-chrome",
                                          "google-chrome-stable")]
    candidates += ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                   "/Applications/Chromium.app/Contents/MacOS/Chromium"]
    for candidate in candidates:
        if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return str(Path(candidate).resolve())
    raise SystemExit("Chromium was not found. Install Chrome/Chromium and pass --chromium PATH.")


def browser_urls(primary, named):
    """Keep the default URL and named profiles in one validated pool."""
    from browser_bridge import BrowserError, provider_url
    if (not isinstance(named, dict) or len(named) >= MAX_ACCOUNTS or DEFAULT_ACCOUNT in named
            or not all(valid_account(k) and isinstance(v, str) and v for k, v in named.items())):
        raise SystemExit("Invalid browser accounts. Use distinct lowercase IDs other than default.")
    try:
        urls = {DEFAULT_ACCOUNT: provider_url(MODEL, primary)}
        urls.update({name: provider_url(MODEL, value) for name, value in named.items()})
    except BrowserError as exc:
        raise SystemExit("Browser setup failed: " + exc.code) from None
    if named and MODEL == "duetomation":
        if len(set(urls.values())) != len(urls) or any("/duet/chan_" not in url for url in urls.values()):
            raise SystemExit("Each Duet account needs a distinct owner-only private channel URL.")
    return urls


def read_config(home):
    path = home / CONFIG_NAME
    if not path.exists():
        return {}
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077 or st.st_nlink != 1:
        raise SystemExit("The 2api settings must be a private regular file (0600).")
    if st.st_size > 8192:
        raise SystemExit("Invalid 2api settings size.")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise SystemExit("Cannot read 2api settings. Restore the original settings file.") from None
    if (not isinstance(value, dict) or value.get("schema") != 1 or value.get("provider") != MODEL
            or set(value) - {"schema", "provider", "backend", "chromium", "url", "gadget",
                             "port", "worker_port", "chat_wait", "dispatch_cap", "account_cap", "browser_accounts"}
            or value.get("backend") not in ("browser", "connector", "gadget")
            or (MODEL == "duetomation" and value.get("backend") == "gadget")):
        raise SystemExit("The settings belong to another provider or use an unsupported backend.")
    for name in ("chromium", "url", "gadget"):
        if value.get(name) is not None and not isinstance(value[name], str):
            raise SystemExit("Invalid 2api settings field: " + name)
    validate_options(value)
    if "browser_accounts" in value:
        browser_urls(value.get("url"), value["browser_accounts"])
    return value


def validate_options(config):
    for name in ("port", "worker_port"):
        if name in config and (type(config[name]) is not int or not 1 <= config[name] <= 65535):
            raise SystemExit("Invalid API port: " + name)
    if config.get("port", DEFAULT_PORT) == config.get("worker_port", DEFAULT_PORT + 1):
        raise SystemExit("Owner and connector ports must differ.")
    if "chat_wait" in config and (type(config["chat_wait"]) is not int or not 0 <= config["chat_wait"] <= 600):
        raise SystemExit("chat_wait must be a whole number from 0 to 600.")
    for name in ("dispatch_cap", "account_cap"):
        if config.get(name) is not None and (type(config[name]) is not int or config[name] < 1):
            raise SystemExit(name + " must be a positive whole number.")


def write_config(home, value):
    encoded = json.dumps(value, ensure_ascii=False, indent=2) + "\n"
    if len(encoded.encode("utf-8")) > 8192:
        raise SystemExit("Invalid 2api settings size.")
    fd, filename = tempfile.mkstemp(prefix=".api-product-", dir=home)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(encoded)
            out.flush()
            os.fsync(out.fileno())
        os.replace(filename, home / CONFIG_NAME)
        directory = os.open(home, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(filename):
            os.unlink(filename)


def initialize(home):
    import server
    server.private(home)
    with server.instance(home):
        path = home / "jobs.sqlite3"
        first = (not path.exists() and not any(home.glob("*.key"))
                 and not (home / CONFIG_NAME).exists() and not (home / "browser").exists())
        if not first:
            server.keys(home)
        server.Ledger(path, create=first)
        server.keys(home, first)


def main(argv=None):
    import server
    argsv = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(prog=ALIAS,
        description=PRODUCT + ": a text API for your own provider session; no provider substitution.")
    commands = ("setup", "login", "serve", "status", "account-remove")
    if MODEL == "duetomation":
        commands += ("allow-claude-plan", "revoke-claude-plan")
    parser.add_argument("command", nargs="?", choices=commands, default="serve")
    parser.add_argument("--home", type=Path, help="Private product state; defaults to the existing project state.")
    parser.add_argument("--backend", choices=("browser", "connector", "gadget") if MODEL == "musemation"
                        else ("browser", "connector"))
    parser.add_argument("--chromium", help="Absolute Chrome or Chromium executable.")
    parser.add_argument("--url", help="Dedicated Duet channel URL; Muse uses a new thread per request.")
    parser.add_argument("--gadget", help="Paired Linux musegadget executable (Muse only).")
    parser.add_argument("--headless", action="store_true", help="Serve an already signed-in profile without a window.")
    parser.add_argument("--port", type=int)
    parser.add_argument("--worker-port", type=int)
    parser.add_argument("--chat-wait", type=int)
    parser.add_argument("--dispatch-cap", type=int, help="Local dispatch cap per rolling five-hour window.")
    parser.add_argument("--account-cap", type=int, help="Local dispatch cap per account in the same window.")
    parser.add_argument("--account", help="Browser profile ID for setup, login or account-remove.")
    args = parser.parse_args(argsv)
    if args.account is not None and (args.command not in ("setup", "login", "account-remove")
                                     or not valid_account(args.account)):
        parser.error("Use --account with setup, login or account-remove and a valid lowercase account ID.")
    if os.name != "posix":
        parser.error("The current release supports macOS and Linux.")
    home = (args.home or Path(os.getenv(MODEL.upper() + "_HOME") or server.DEFAULT_HOME)).expanduser().absolute()
    os.environ[MODEL.upper() + "_HOME"] = str(home)
    current = read_config(home)
    for key, fallback in (("port", DEFAULT_PORT), ("worker_port", DEFAULT_PORT + 1),
                          ("chat_wait", 60), ("dispatch_cap", None), ("account_cap", None)):
        if getattr(args, key) is None:
            setattr(args, key, current.get(key, fallback))
    os.environ[MODEL.upper() + "_PORT"] = str(args.port)
    if args.command in ("allow-claude-plan", "revoke-claude-plan"):
        original = sys.argv
        try:
            sys.argv = ["server.py", args.command]
            return server.main()
        finally:
            sys.argv = original
    if args.command == "status":
        import client
        port, key = client.owner_config()
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("GET", "/v1/readiness", headers={"Authorization": "Bearer " + key})
            answer = conn.getresponse()
            raw = answer.read(65537)
            if len(raw) > 65536 or answer.getheader("Content-Type", "").split(";")[0] != "application/json":
                raise SystemExit("Invalid status response.")
            print(json.dumps(json.loads(raw), ensure_ascii=False, indent=2))
            if answer.status != 200:
                raise SystemExit(1)
        finally:
            conn.close()
        return
    account = args.account or DEFAULT_ACCOUNT
    named = dict(current.get("browser_accounts", {}))
    if args.command == "account-remove":
        if account not in named:
            parser.error("Select a registered non-default browser account with --account.")
        with server.instance(home):
            if read_config(home) != current:
                parser.error("Settings changed. Read the current accounts before editing.")
            if server.Ledger(home / "jobs.sqlite3").browser_busy():
                parser.error("Finish or cancel pending browser work before changing the pool.")
            del named[account]
            if named:
                current["browser_accounts"] = named
            else:
                del current["browser_accounts"]
            write_config(home, current)
        print("Removed from the browser pool. Profile files and receipts were kept.")
        return
    if args.account is not None and (args.backend or current.get("backend", "browser")) != "browser":
        parser.error("Use server.py account-add for connector accounts. --account selects a browser profile.")
    if account != DEFAULT_ACCOUNT and not current.get("url"):
        parser.error("Set up the default browser account first.")
    initialize(home)
    config = {**current, "schema": 1, "provider": MODEL,
              "backend": args.backend or current.get("backend", "browser"),
              "port": args.port, "worker_port": args.worker_port,
              "chat_wait": args.chat_wait, "dispatch_cap": args.dispatch_cap}
    if args.account_cap is not None:
        config["account_cap"] = args.account_cap
    validate_options(config)
    for key in ("chromium", "gadget"):
        value = getattr(args, key)
        if value is not None:
            config[key] = value
    if args.url is not None and config["backend"] != "browser":
        parser.error("--url is a browser option.")
    if args.url is not None and account == DEFAULT_ACCOUNT:
        config["url"] = args.url
    if args.command == "setup":
        # Set up local files only. No browser, model request or billing approval.
        if config["backend"] == "browser":
            config["chromium"] = chromium_path(config.get("chromium"))
            if account != DEFAULT_ACCOUNT:
                if MODEL == "duetomation" and not args.url and account not in named:
                    parser.error("Pass --url for the new account's private Duet channel.")
                named[account] = args.url or named.get(account) or config["url"]
            urls = browser_urls(config.get("url"), named)
            config["url"] = urls.pop(DEFAULT_ACCOUNT)
            if urls:
                config["browser_accounts"] = urls
        if config["backend"] == "gadget" and not config.get("gadget"):
            parser.error("Pass --gadget with the absolute paired Linux CLI path.")
        with server.instance(home):
            if read_config(home) != current:
                parser.error("Settings changed. Read the current accounts before editing.")
            if (any(current.get(k) != config.get(k) for k in ("browser_accounts", "url"))
                    and server.Ledger(home / "jobs.sqlite3").browser_busy()):
                parser.error("Finish or cancel pending browser work before changing the pool.")
            write_config(home, config)
        print(PRODUCT + " settings ready in " + str(home / CONFIG_NAME))
        print("API: http://127.0.0.1:" + str(args.port) + "/v1  Model: " + ALIAS)
        print("API key file: " + str(home / "owner.key") + " (kept private; never printed)")
        if MODEL == "duetomation":
            print("Duet dispatch remains blocked until the owner explicitly allows shared Claude plan use.")
        return
    if args.command == "login":
        if config["backend"] != "browser":
            parser.error("login is only for the browser backend.")
        if account != DEFAULT_ACCOUNT and account not in named:
            parser.error("Register the named profile with setup --account first.")
        if account != DEFAULT_ACCOUNT and args.url is not None:
            named[account] = args.url
        url = browser_urls(config.get("url"), named)[account]
        from browser_bridge import BrowserBridge
        # The same exclusive server lock prevents login while another process is using this state.
        with server.instance(home):
            from browser_bridge import BrowserError
            try:
                bridge = BrowserBridge(MODEL, home, chromium_path(config.get("chromium")),
                                       url=url, headless=False, account=account)
            except BrowserError as exc:
                parser.error("Browser setup failed: " + exc.code)
            try:
                print("Sign in in the dedicated browser window. No password or cookie is read by this CLI.")
                print("Press Ctrl+C when finished; Chromium saves its own profile.")
                while True:
                    state = bridge.status()
                    print(json.dumps({k: state[k] for k in ("ready", "code", "provider", "context") if k in state}),
                          flush=True)
                    if state.get("restart_required"):
                        raise SystemExit("Browser stopped: " + state.get("code", "browser_unavailable"))
                    time.sleep(5)
            except KeyboardInterrupt:
                pass
            finally:
                bridge.close()
        return
    values = ["server.py", "serve", "--api-product", "--keyless-chat",
              "--port", str(args.port), "--worker-port", str(args.worker_port),
              "--chat-wait", str(args.chat_wait)]
    if args.dispatch_cap is not None:
        values += ["--duet-cap" if MODEL == "duetomation" else "--muse-cap", str(args.dispatch_cap)]
    if args.account_cap is not None:
        values += ["--account-cap", str(args.account_cap)]
    if config["backend"] == "browser":
        values += ["--browser-chromium", chromium_path(config.get("chromium"))]
        if config.get("url"):
            values += ["--browser-url", config["url"]]
        if args.headless:
            values.append("--browser-headless")
    elif config["backend"] == "gadget":
        if not config.get("gadget"):
            parser.error("Set up a paired --gadget executable first.")
        values += ["--muse-gadget", config["gadget"]]
    original = sys.argv
    try:
        sys.argv = values
        server.main()
    finally:
        sys.argv = original
