"""Optional 2api product entry points and a local, authenticated discovery surface."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import errno
import fcntl
import http.client
import json
import os
from pathlib import Path
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time

from ledger import DEFAULT_ACCOUNT, MAX_ACCOUNTS, MODELS, VERSION, require, valid_account

MODEL = MODELS[0]
PRODUCT = "Duet2api" if MODEL == "duetomation" else "Muse2api"
ALIAS = PRODUCT.lower()
DEFAULT_PORT = 8087 if MODEL == "duetomation" else 8089
CONFIG_NAME = "api-product.json"
REPO_URL = ("https://github.com/remorser58/Duetomation" if MODEL == "duetomation"
            else "https://github.com/remorser58/Musemation")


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
        "browser_session": browser_session(db) if browser else None,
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


def browser_session(db):
    """Whether the pool sends through its own profiles or through a browser its owner already signed in to."""
    runners = getattr(db, "browser_runners", {})
    attached = any(getattr(runner.bridge, "attached", None) for runner in runners.values())
    return "existing_profile" if attached else "dedicated_profile"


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
    raise SystemExit("Chrome 또는 Chromium을 설치하세요. 다른 위치에 설치한 경우 --chromium으로 실행 파일을 지정하세요.")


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


def session_profiles(config):
    """The accounts that send through an already signed-in browser profile, as {account: (kind, profile)}.

    `kind` is "aside" with an Aside Browser profile ID, or "chrome" with the directory name of a
    Google Chrome profile.
    """
    from browser_bridge import ASIDE_PROFILE, CHROME_PROFILE
    names = {DEFAULT_ACCOUNT, *config.get("browser_accounts", {})}
    sessions = {}
    for kind, pattern in (("aside", ASIDE_PROFILE), ("chrome", CHROME_PROFILE)):
        chosen = config.get(kind + "_profiles", {})
        if (not isinstance(chosen, dict) or not set(chosen) <= names or set(chosen) & set(sessions)
                or not all(isinstance(v, str) and pattern.fullmatch(v) for v in chosen.values())
                or len(set(chosen.values())) != len(chosen)):
            raise SystemExit("Invalid signed-in browser profiles. Give each browser account its own "
                             "Aside profile ID or Chrome profile directory.")
        sessions.update({name: (kind, profile) for name, profile in chosen.items()})
    return sessions


def store_sessions(config, sessions):
    """Writes {account: (kind, profile)} into the settings, one key for each browser that has any."""
    for kind in ("aside", "chrome"):
        config.pop(kind + "_profiles", None)
        chosen = {name: profile for name, (place, profile) in sessions.items() if place == kind}
        if chosen:
            config[kind + "_profiles"] = chosen


def session_label(session):
    kind, profile = session
    return "Aside " + profile[:8] if kind == "aside" else "Chrome " + profile


def aside_listing():
    """Aside Browser profiles of this computer as [(profile ID, label, connected)]. Empty without Aside."""
    from browser_bridge import ASIDE_PROFILE, aside_command
    command = aside_command()
    if not command:
        return []
    try:
        answer = subprocess.run([command, "host", "profiles", "--json"], stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=20)
        rows = json.loads(answer.stdout)["profiles"] if answer.returncode == 0 else []
        return [(row["profileId"], str(row.get("label") or row["profileId"][:8])[:60], row.get("connected") is True)
                for row in rows if isinstance(row, dict) and isinstance(row.get("profileId"), str)
                and ASIDE_PROFILE.fullmatch(row["profileId"])]
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return []


def chrome_listing():
    """Google Chrome profiles of this Mac as [(directory, label, scripted)]. Empty where Chrome cannot be reached.

    `scripted` says the owner turned on "Allow JavaScript from Apple Events" in that profile.
    """
    from browser_bridge import CHROME_PROFILE, chrome_root, chrome_tools
    if not chrome_tools():
        return []
    root, rows = chrome_root(), []
    try:
        known = json.loads((root / "Local State").read_text(encoding="utf-8"))["profile"]["info_cache"]
        for directory in sorted(known, key=lambda name: (name != "Default", len(name), name)):
            if not CHROME_PROFILE.fullmatch(directory) or not isinstance(known[directory], dict):
                continue
            try:
                settings = json.loads((root / directory / "Preferences").read_text(encoding="utf-8"))
                scripted = settings["browser"]["allow_javascript_apple_events"] is True
            except (OSError, ValueError, KeyError, TypeError):
                scripted = False
            rows.append((directory, str(known[directory].get("name") or directory)[:60], scripted))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return []
    return rows


def session_states(sessions):
    """What each signed-in profile shows for this provider, as {(kind, profile): status code}. Sends nothing."""
    from browser_bridge import BrowserBridge, BrowserError

    def look(session):
        with tempfile.TemporaryDirectory(prefix="2api-session-") as scratch:
            try:
                with BrowserBridge(MODEL, Path(scratch).resolve(), None, **dict([session])) as bridge:
                    until = time.monotonic() + 8
                    while True:
                        code = bridge.status()["code"]
                        if code == "browser_window_hidden":
                            # The window opened behind its owner's. Chrome reads no page it does not show.
                            code = bridge.sight()["code"]
                        # A page that still loads its app says nothing about the account yet.
                        if code != "browser_page_not_ready" or time.monotonic() >= until:
                            return code
                        time.sleep(.5)
            except BrowserError as exc:
                return exc.code

    if not sessions:
        return {}
    with ThreadPoolExecutor(max_workers=min(4, len(sessions))) as pool:
        return dict(zip(sessions, pool.map(look, sessions)))


# A page in one of these states belongs to a signed-in account.
SIGNED_IN = ("ready", "browser_channel_required", "browser_channel_selected", "browser_provider_busy",
             "browser_activity_unavailable", "browser_draft_present")


def choose_session(account, attached):
    """Where `account` signs in: (kind, profile) of an Aside or Chrome profile, or None for a dedicated window.

    Asks only when this computer has such a profile no other account uses.
    """
    taken = {session for name, session in attached.items() if name != account}
    listing = [row for row in (*((("aside", profile), label, usable) for profile, label, usable in aside_listing()),
                               *((("chrome", profile), label, usable) for profile, label, usable in chrome_listing()))
               if row[0] not in taken]
    if not listing:
        return attached.get(account)
    print("이미 로그인된 브라우저 프로필을 찾습니다.", flush=True)
    states = session_states([session for session, _, usable in listing if usable])
    signed, others, unset = [], [], []
    for session, label, _ in listing:
        kind, profile = session
        browser = "Aside" if kind == "aside" else "Chrome"
        # Two profiles can carry the same name. The start of the ID, or the directory, tells them apart.
        mark = profile[:8] if kind == "aside" else profile
        shown = label if label == mark else f"{label}  ·  {mark}"
        code = states.get(session, "aside_profile_disconnected" if kind == "aside" else "chrome_scripting_off")
        if code in SIGNED_IN:
            signed.append((session, f"이미 로그인된 {browser} 프로필 사용  ·  {shown}"))
        elif code == "chrome_scripting_off":
            unset.append((session, shown))
        else:
            note = {"login_required": "로그인 필요", "aside_profile_disconnected": "창 닫힘",
                    "browser_human_check_required": "본인 확인 필요", "browser_page_not_ready": "화면 준비 안 됨",
                    "browser_window_hidden": "창이 가려져 확인하지 못함",
                    "chrome_automation_denied": "Chrome 제어 허용 필요", "quota_exhausted": "사용량 한도"}.get(code, code)
            others.append((session, f"{browser} 프로필 사용  ·  {shown}  ·  {note}"))
    options = [*signed, (None, "전용 창에서 새로 로그인"), *others]
    if unset:
        # Chrome profiles that do not take scripts yet stay out of the first list. Signing in turns the setting on.
        options.append((unset, "다른 Chrome 프로필 사용  ·  스크립트 허용을 켜는 단계가 있습니다"))
    chosen = choose(f"[{account}] {PRODUCT} 로그인 위치", options)
    if chosen is not unset:
        return chosen
    print("Chrome의 'Apple Events의 JavaScript 허용'을 켜면 Chrome 제어를 허용받은 다른 앱도 그 프로필의 탭에서 "
          "스크립트를 실행할 수 있습니다. 이 용도로만 쓰는 프로필을 권합니다.", flush=True)
    return choose("사용할 Chrome 프로필", unset)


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
            or set(value) - {"schema", "provider", "backend", "chromium", "url", "gadget", "port", "worker_port",
                             "chat_wait", "dispatch_cap", "account_cap", "browser_accounts", "aside_profiles",
                             "chrome_profiles"}
            or value.get("backend") not in ("browser", "connector", "gadget")
            or (MODEL == "duetomation" and value.get("backend") == "gadget")):
        raise SystemExit("The settings belong to another provider or use an unsupported backend.")
    for name in ("chromium", "url", "gadget"):
        if value.get(name) is not None and not isinstance(value[name], str):
            raise SystemExit("Invalid 2api settings field: " + name)
    validate_options(value)
    if "browser_accounts" in value:
        browser_urls(value.get("url"), value["browser_accounts"])
    session_profiles(value)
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


def node_requirement():
    node = shutil.which("node")
    if not node:
        raise SystemExit("Node.js 22 이상을 설치한 뒤 터미널을 다시 열어 주세요.")
    try:
        version = subprocess.check_output([node, "--version"], text=True, timeout=5).strip()
        major = int(version.removeprefix("v").split(".")[0])
    except (OSError, ValueError, subprocess.SubprocessError):
        raise SystemExit("node --version으로 Node.js 설치 상태를 확인하세요.") from None
    if major < 22:
        raise SystemExit(f"Node.js {version}이 설치돼 있습니다. 22 이상으로 업데이트하세요.")


def browser_requirements(chromium):
    node_requirement()
    return chromium_path(chromium)


def connection_info(home, config):
    print(f"{PRODUCT} {VERSION} · {config['backend']}")
    print(f"Base URL  http://127.0.0.1:{config['port']}/v1")
    print(f"모델      {ALIAS}")
    print(f"키 파일   {home / 'owner.key'} (내용은 표시하지 않습니다)")
    if config["backend"] == "browser":
        attached = session_profiles(config)
        names = [name + (f" ({session_label(attached[name])})" if name in attached else "")
                 for name in (DEFAULT_ACCOUNT, *config.get("browser_accounts", {}))]
        print("등록 프로필  " + ", ".join(names))
    print(f"계정 관리  python3 {ALIAS}.py manage --home {shlex.quote(str(home))}", flush=True)


def nudge_star_once(first_setup):
    if not first_setup:
        return False
    print(f"★ 도움이 되셨다면 GitHub Star로 응원해 주세요  {REPO_URL}", flush=True)
    return True


def sign_in(home, config, account, url, guided):
    from browser_bridge import BrowserBridge, BrowserError
    session = session_profiles(config).get(account)
    try:
        bridge = BrowserBridge(MODEL, home, None if session else chromium_path(config.get("chromium")),
                               url=url, headless=False, account=account, **dict([session] if session else []))
    except BrowserError as exc:
        raise SystemExit("브라우저 설정을 확인하세요. " + SESSION_HELP.get(exc.code, exc.code)) from None
    if session:
        print(f"[{account}] {session_label(session)} 프로필의 기존 로그인을 사용합니다. " +
              ("새 창은 열지 않습니다." if session[0] == "aside" else "그 프로필에 전용 창 하나를 엽니다."), flush=True)
    else:
        print(f"[{account}] 열리는 전용 창에서 로그인하세요. 기존 브라우저 로그인은 가져오지 않습니다.", flush=True)
    if guided and MODEL == "duetomation" and "/duet/chan_" not in bridge.url:
        print(({"aside": "Aside에 새로 열린 Claude Duet 탭에서 ", "chrome": "Chrome에 새로 열린 Claude Duet 창에서 "}[session[0]]
               if session else "") +
              "본인만 참여한 비공개 채널을 열거나 새로 만드세요. 확인된 채널 주소를 자동으로 저장합니다.", flush=True)
    if not guided:
        print("로그인이 끝나면 이 터미널에서 Ctrl+C를 누르세요.", flush=True)
    last = None
    try:
        while True:
            state = bridge.status()
            code = state["code"]
            if state.get("restart_required") or code in ("node_missing", "node_version_unsupported",
                    "browser_directory_refused", "browser_profile_refused", "browser_profile_busy",
                    "browser_account_changed", "browser_driver_unavailable", "browser_directory_unavailable"):
                raise SystemExit(f"[{account}] {code}. " + SESSION_HELP.get(
                    code, "전용 프로필과 로그인 계정을 확인한 뒤 다시 시작하세요."))
            if guided and state.get("ready"):
                return bridge.url
            if guided and code == "browser_channel_selected" and state.get("account_identity_verified"):
                return "https://claude.ai/duet/" + state["channel"]
            if (guided and "/duet/chan_" in bridge.url and code in
                    ("browser_channel_changed", "browser_channel_unavailable", "browser_channel_refused")):
                if choose(f"[{account}] 등록 채널을 사용할 수 없습니다.", [(True, "다른 비공개 채널 선택"), (False, "중단")]):
                    return None
                raise SystemExit(0)
            if guided and code == "quota_exhausted":
                raise SystemExit(f"[{account}] 사용량 한도를 확인하세요. 설정은 변경하지 않았습니다.")
            if code != last:
                hint = {
                    "login_required": "공식 로그인과 본인 확인을 마쳐 주세요.",
                    "browser_channel_required": "채널을 선택하면 소유자와 참여자를 확인합니다.",
                    "browser_channel_refused": "소유자 이외에 멤버나 게스트가 없는 비공개 채널을 선택하세요.",
                    "browser_channel_changed": "설정한 채널을 열거나 setup --url로 주소를 변경하세요.",
                    "browser_human_check_required": "브라우저에 표시된 본인 확인을 마쳐 주세요.",
                    "browser_draft_present": "입력 중인 초안을 직접 정리해 주세요.",
                    "browser_page_not_ready": "입력창을 기다리고 있습니다. 로그인이 필요하면 열린 창에서 진행하세요.",
                    "browser_window_hidden": SESSION_HELP["browser_window_hidden"],
                    "browser_rate_limited": "제공자가 요청을 잠시 제한했습니다. 곧 다시 확인합니다.",
                    "browser_activity_unavailable": "작업 상태를 읽지 못했습니다. 곧 다시 확인합니다.",
                    "chrome_scripting_off": SESSION_HELP["chrome_scripting_off"] + " 켜면 자동으로 이어집니다.",
                    "ready": "로그인 확인이 끝났습니다. Ctrl+C로 로그인 창을 닫으세요.",
                }.get(code, "전용 브라우저의 상태를 확인하세요.")
                print(f"[{account}] {code}  {hint}", flush=True)
                if session and code in OWNER_ACTION:
                    # Aside keeps the tab out of its owner's sight until it is handed over. Chrome raises its window.
                    bridge.show(f"{PRODUCT}: {hint}")
                last = code
            time.sleep(2)
    finally:
        bridge.close()


# Page states that wait for the owner to act in the tab.
OWNER_ACTION = ("login_required", "browser_channel_required", "browser_channel_refused", "browser_channel_changed",
                "browser_human_check_required", "browser_draft_present", "chrome_scripting_off",
                "browser_window_hidden")
# What the owner does when an attached Aside or Chrome profile cannot be reached.
SESSION_HELP = {
    "aside_missing": "Aside CLI를 찾을 수 없습니다. Aside를 설치하거나 전용 창 로그인을 선택하세요.",
    "aside_unavailable": "Aside에 연결할 수 없습니다. Aside 앱을 실행한 뒤 다시 시작하세요.",
    "aside_profile_disconnected": "Aside에서 이 프로필의 창을 연 뒤 다시 시작하세요.",
    "aside_tab_unavailable": "Aside 프로필 ID를 aside host profiles로 확인한 뒤 다시 시작하세요.",
    "chrome_session_unsupported": "Chrome 프로필 연결은 macOS에서만 됩니다. 전용 창 로그인을 선택하세요.",
    "chrome_profile_missing": "이 이름의 Chrome 프로필이 없습니다. chrome://version의 프로필 경로 끝 이름을 확인하세요.",
    "chrome_window_unavailable": "Chrome에 창을 열지 못했습니다. Google Chrome을 실행한 뒤 다시 시작하세요.",
    "chrome_automation_denied": "시스템 설정 > 개인정보 보호 및 보안 > 자동화에서 이 터미널의 Google Chrome 제어를 허용하세요.",
    "chrome_scripting_off": "그 Chrome 프로필 창의 메뉴에서 보기 > 개발자 > 'Apple Events의 JavaScript 허용'을 켜세요.",
    "chrome_scripting_blocked": "관리 정책이 Chrome의 스크립트 실행을 막고 있습니다. 전용 창 로그인을 선택하세요.",
    "browser_window_hidden": "Chrome은 화면 어디에도 보이지 않는 창의 페이지를 멈춥니다. 이 세션의 창이 일부라도 보이게 두세요. "
                             "완전히 가려졌거나, Dock에 들어갔거나, 다른 데스크탑에 있으면 요청이 기다립니다.",
}


def read_status(home):
    import client
    try:
        port, key = client.owner_config()
    except client.ClientError:
        raise SystemExit(f"소유자 키를 읽을 수 없습니다. python3 {ALIAS}.py doctor --home {shlex.quote(str(home))}로 설정 폴더를 확인하세요.") from None
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", "/v1/readiness", headers={"Authorization": "Bearer " + key})
        answer = conn.getresponse()
        raw = answer.read(65537)
        if len(raw) > 65536 or answer.getheader("Content-Type", "").split(";")[0] != "application/json":
            raise SystemExit("Invalid status response.")
        body = json.loads(raw)
        if not isinstance(body, dict) or body.get("object") != ALIAS + ".readiness":
            raise SystemExit(f"포트 {port}에서 {PRODUCT}를 확인할 수 없습니다. 실행 중인 서버를 확인하세요.")
        return answer.status, body
    except (OSError, http.client.HTTPException, ValueError):
        raise SystemExit(f"포트 {port}에 연결할 수 없습니다. python3 {ALIAS}.py start --home {shlex.quote(str(home))}로 서버를 실행하세요.") from None
    finally:
        conn.close()


def choose(title, options):
    print("\n" + title)
    for index, (_, label) in enumerate(options, 1):
        print(f"  {index}  {label}")
    while True:
        answer = input("선택 [Enter 1 / q 종료] ").strip().lower() or "1"
        if answer == "q":
            raise SystemExit(0)
        if answer.isascii() and answer.isdigit() and len(answer) <= 2 and 1 <= int(answer) <= len(options):
            return options[int(answer) - 1][0]
        print(f"1부터 {len(options)} 사이의 번호를 입력하세요.")


def select_ports(config):
    # Check both sockets together, without contacting an unrelated local service.
    with socket.socket() as owner, socket.socket() as worker:
        for key, sock in (("port", owner), ("worker_port", worker)):
            # Match the HTTP listener so a just-closed connection does not force a port change.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            port = config[key]
            try:
                sock.bind(("127.0.0.1", port))
            except OSError as exc:
                if exc.errno != errno.EADDRINUSE:
                    raise SystemExit(f"포트 {port}을 열 수 없습니다. {exc.strerror}") from None
                sock.bind(("127.0.0.1", 0))
                free = sock.getsockname()[1]
                if choose(f"포트 {port} 사용 중", [(True, f"빈 포트 {free}로 변경하고 저장"),
                                                (False, "설정을 유지하고 종료")]):
                    config[key] = free
                else:
                    raise SystemExit(0)


def start_menu(current, config, args):
    if not current and not args.backend and not args.url and not args.account:
        options = [("browser", "브라우저로 직접 연결"), ("connector", "기존 커넥터로 연결")]
        if MODEL == "musemation" and sys.platform.startswith("linux"):
            options.append(("gadget", "페어링된 Muse 기기 사용"))
        config["backend"] = choose(PRODUCT + " · 처음 연결", options)
    if config["backend"] == "gadget" and not config.get("gadget"):
        config["gadget"] = input("페어링된 musegadget 실행 파일 경로  ").strip()
    if config["backend"] != "browser":
        return None
    names = [DEFAULT_ACCOUNT, *config.get("browser_accounts", {})]
    if (args.account or not current or (args.backend and args.backend != current.get("backend")) or args.url
            or args.aside_profile is not None or args.chrome_profile is not None):
        return args.account or DEFAULT_ACCOUNT
    options = [("run", "저장된 계정으로 시작"), ("add", "계정 추가 후 시작"),
               ("login", "다시 로그인할 계정 선택")]
    action = choose(PRODUCT + " · " + ", ".join(names), options)
    if action == "add":
        if len(names) >= MAX_ACCOUNTS:
            raise SystemExit(f"최대 {MAX_ACCOUNTS}개까지 등록할 수 있습니다.")
        while True:
            name = input("새 계정 별칭 [빈칸으로 취소] ").strip()
            if not name:
                raise SystemExit(0)
            if valid_account(name) and name not in names:
                return name
            print("기존 이름과 다른 영문 소문자 또는 숫자로 시작하는 별칭을 입력하세요. 최대 32자입니다.")
    if action == "login":
        return choose("로그인할 계정", [(name, name) for name in names])
    if MODEL == "duetomation" and "/duet/chan_" not in config.get("url", ""):
        return DEFAULT_ACCOUNT
    return None


def diagnose(home, config):
    connection_info(home, config)
    issues = []
    if not (home / CONFIG_NAME).is_file():
        issues.append("아직 저장된 설정이 없습니다.")
    if config["backend"] == "browser":
        attached = session_profiles(config)
        try:
            if all(name in attached for name in (DEFAULT_ACCOUNT, *config.get("browser_accounts", {}))):
                node_requirement()
            else:
                browser_requirements(config.get("chromium"))
        except SystemExit as exc:
            issues.append(str(exc))
        kinds = {kind for kind, _ in attached.values()}
        seen = {profile: connected for profile, _, connected in aside_listing()} if "aside" in kinds else {}
        scripted = {profile: usable for profile, _, usable in chrome_listing()} if "chrome" in kinds else {}
        for name, (kind, profile) in attached.items():
            if kind == "aside" and not seen.get(profile):
                issues.append(f"[{name}] " + ("Aside에서 프로필 " + profile[:8] + "의 창을 여세요." if profile in seen
                                              else SESSION_HELP["aside_tab_unavailable"]))
            if kind == "chrome" and not scripted.get(profile):
                issues.append(f"[{name}] " + SESSION_HELP["chrome_scripting_off" if profile in scripted
                                                           else "chrome_profile_missing"])
        if MODEL == "duetomation" and "/duet/chan_" not in config.get("url", ""):
            issues.append("Duet 비공개 채널을 선택해야 합니다.")
    if config["backend"] == "gadget" and not (sys.platform.startswith("linux")
            and os.path.isfile(config.get("gadget", "")) and os.access(config.get("gadget", ""), os.X_OK)):
        issues.append("페어링된 기기 실행 파일을 확인하세요.")
    if (home / CONFIG_NAME).is_file():
        import server
        try:
            server.keys(home)
        except SystemExit as exc:
            issues.append(str(exc))
        if not (home / "jobs.sqlite3").is_file():
            issues.append("작업 원장이 없습니다. 기존 폴더를 복원하세요.")
    if issues:
        for issue in issues:
            print("- " + issue)
        print(f"시작  python3 {ALIAS}.py start --home {shlex.quote(str(home))}")
        raise SystemExit(1)
    print("저장된 설정과 실행 환경을 확인했습니다. 실시간 연결은 status로 확인하세요.")


def manage_accounts(home, config):
    import client
    try:
        caps = client.status()
        if caps.get("api_product", {}).get("name") != PRODUCT:
            raise SystemExit("지정한 포트에서 실행 중인 2API 제품을 확인하세요.")
        connection_info(home, config)
        while True:
            _, status = read_status(home)
            table = client.request("GET", "/v1/accounts")
            options = [(None, "새로고침")]
            for row in table["data"]:
                paused = row["paused"]
                used = str(row["dispatches_5h"]) + "/" + str(row["cap_5h"] or "∞")
                state = status.get("browser_accounts", {}).get(row["account"], {})
                code = paused or table["paused"] or state.get("code") or status["code"]
                code = {"duet_credit_source_unverified":"공유 플랜 미승인", "login_required":"로그인 필요",
                        "connector_requires_worker":"작업자 연결 대기", "ready":"준비됨", "manual":"일시정지",
                        "browser_starting":"시작 중", "provider_busy":"처리 중",
                        "browser_window_hidden":"창이 가려짐"}.get(code, code)
                action = "상한 확인" if paused == "account_dispatch_cap" else "재개" if paused else "일시정지"
                label = f"{row['account']}  {code}  5시간 {used}건  진행 {row['in_flight']}건  · {action}"
                options.append((row, label))
            selected = choose("연결 상태  " + (table["paused"] or status["code"]), options)
            if selected is None:
                continue
            name = selected["account"]
            if selected["paused"] == "account_dispatch_cap":
                print("계정 상한은 시간에 따라 해제됩니다.")
                continue
            action = "resume" if selected["paused"] else "pause"
            prompt = "이전 전송 결과를 확인했습니다. 배정 재개" if selected["paused"] else "배정 일시정지"
            if choose(name, [(False, "돌아가기"), (True, prompt)]):
                client.account_control(name, action)
    except client.ClientError as exc:
        raise SystemExit(f"{PRODUCT} 연결 확인 실패. {exc}") from None


def run_server(argv):
    import server
    original = sys.argv
    try:
        sys.argv = ["server.py", *argv]
        server.main()
    finally:
        sys.argv = original


def main(argv=None):
    try:
        return run(argv)
    except (EOFError, KeyboardInterrupt):
        print("\n종료했습니다.")
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            raise SystemExit(f"포트가 사용 중입니다. python3 {ALIAS}.py start로 다른 포트를 선택하세요.") from None
        raise SystemExit(f"{PRODUCT} 실행 실패. {exc.strerror or exc}") from None


def run(argv=None):
    import server
    argsv = list(sys.argv[1:] if argv is None else argv)
    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    parser = argparse.ArgumentParser(prog=ALIAS, description=PRODUCT + " · 내 계정으로 사용하는 로컬 텍스트 API",
        epilog="start  연결하고 실행  |  doctor  설치 점검  |  status  서버 상태  |  manage  계정 제어")
    commands = ("start", "doctor", "manage", "setup", "login", "serve", "status", "account-remove")
    if MODEL == "duetomation":
        commands += ("allow-claude-plan", "revoke-claude-plan")
    parser.add_argument("command", nargs="?", choices=commands, default="start" if interactive and not argsv else "serve")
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
    parser.add_argument("--account", help="Browser profile ID for start, setup, login or account-remove.")
    parser.add_argument("--aside-profile", metavar="ID",
                        help="Send through an Aside Browser profile that is already signed in (IDs: aside host "
                             "profiles). 'off' returns the account to a dedicated window.")
    parser.add_argument("--chrome-profile", metavar="DIRECTORY",
                        help="Send through a Google Chrome profile on this Mac that is already signed in, by its "
                             "directory name (Default, Profile 1, ...). 'off' returns the account to a dedicated window.")
    args = parser.parse_args(argsv)
    from browser_bridge import ASIDE_PROFILE, CHROME_PROFILE
    if args.aside_profile is not None and (args.command not in ("start", "setup") or not (
            args.aside_profile == "off" or ASIDE_PROFILE.fullmatch(args.aside_profile))):
        parser.error("Use --aside-profile with start or setup and an ID from `aside host profiles`, or off.")
    if args.chrome_profile is not None and (args.command not in ("start", "setup") or args.aside_profile is not None
            or not (args.chrome_profile == "off" or CHROME_PROFILE.fullmatch(args.chrome_profile))):
        parser.error("Use --chrome-profile alone with start or setup and a profile directory name such as "
                     "'Profile 1', or off.")
    # What the options ask for: a signed-in profile, False for a dedicated window, None for no change.
    wanted = next((False if value == "off" else (kind, value)
                   for kind, value in (("aside", args.aside_profile), ("chrome", args.chrome_profile))
                   if value is not None), None)
    if args.account is not None and (args.command not in ("start", "setup", "login", "account-remove")
                                     or not valid_account(args.account)):
        parser.error("Use --account with start, setup, login or account-remove and a valid lowercase account ID.")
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
        return run_server([args.command])
    if args.command == "status":
        status, body = read_status(home)
        print(json.dumps(body, ensure_ascii=False, indent=2))
        if status != 200:
            raise SystemExit(1)
        return
    guided = args.command == "start"
    if guided and not interactive:
        parser.error("start는 대화형 터미널에서 실행하세요. 자동 실행에는 setup과 serve를 사용하세요.")
    account = args.account or DEFAULT_ACCOUNT
    named = dict(current.get("browser_accounts", {}))
    attached = session_profiles(current)

    def attach(name, session):
        attached.pop(name, None)
        if session:
            attached[name] = session

    if args.command == "account-remove":
        if account not in named:
            parser.error("Select a registered non-default browser account with --account.")
        with server.instance(home):
            if read_config(home) != current:
                parser.error("Settings changed. Read the current accounts before editing.")
            if server.Ledger(home / "jobs.sqlite3").browser_busy():
                parser.error("Finish or cancel pending browser work before changing the pool.")
            del named[account]
            kept = "Its receipts were kept." if account in attached else "Profile files and receipts were kept."
            attach(account, None)
            current.pop("browser_accounts", None)
            if named:
                current["browser_accounts"] = named
            store_sessions(current, attached)
            write_config(home, current)
        print("Removed from the browser pool. " + kept)
        return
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
    if args.command == "doctor":
        return diagnose(home, config)
    if args.command == "manage":
        if not interactive:
            parser.error("manage는 대화형 터미널에서 실행하세요.")
        return manage_accounts(home, config)
    if guided:
        if current and (home / "server.lock").is_file():
            with (home / "server.lock").open("rb") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    if args.account or args.backend or args.url or config["port"] != current.get("port", DEFAULT_PORT):
                        parser.error("서버를 중지한 뒤 설정을 변경하세요.")
                    return manage_accounts(home, config)
        selected = start_menu(current, config, args)
        if config["backend"] == "browser":
            if (selected is None and DEFAULT_ACCOUNT not in attached
                    and not (home / "browser" / MODEL / "bridge-profile.json").is_file()):
                selected = DEFAULT_ACCOUNT
            if selected and wanted is None:
                attach(selected, choose_session(selected, attached))
            elif selected:
                attach(selected, wanted)
            if args.headless and selected and selected not in attached:
                parser.error("첫 로그인에는 브라우저 창이 필요합니다. --headless를 빼고 다시 실행하세요.")
            dedicated = any(name not in attached for name in (DEFAULT_ACCOUNT, *named, selected or DEFAULT_ACCOUNT))
            if not dedicated:
                try:
                    node_requirement()
                except SystemExit as exc:
                    parser.error(str(exc))
            while dedicated:
                try:
                    config["chromium"] = browser_requirements(config.get("chromium"))
                    break
                except SystemExit as exc:
                    correction = choose(str(exc), [("retry", "다시 찾기"), ("path", "브라우저 경로 입력"),
                                                    ("exit", "종료")])
                    if correction == "exit":
                        return
                    config["chromium"] = input("브라우저 실행 파일 경로  ").strip() if correction == "path" else None
        if config["backend"] == "gadget":
            path = config.get("gadget", "")
            if (not sys.platform.startswith("linux") or not os.path.isabs(path)
                    or not os.path.isfile(path) or not os.access(path, os.X_OK)):
                parser.error("페어링된 Linux 기기의 musegadget 실행 파일을 절대 경로로 지정하세요.")
        account = selected or DEFAULT_ACCOUNT
    if args.account is not None and config["backend"] != "browser":
        parser.error("Use server.py account-add for connector accounts. --account selects a browser profile.")
    if account != DEFAULT_ACCOUNT and not current.get("url"):
        parser.error("Set up the default browser account first.")
    if args.url is not None and config["backend"] != "browser":
        parser.error("--url is a browser option.")
    if args.url is not None and account == DEFAULT_ACCOUNT:
        config["url"] = args.url
    if wanted is not None:
        if config["backend"] != "browser":
            parser.error("--aside-profile and --chrome-profile are browser options.")
        attach(account, wanted)
    store_sessions(config, attached)
    initialize(home)
    if args.command == "setup" or guided:
        with server.instance(home):
            if read_config(home) != current:
                parser.error("Settings changed. Read the current accounts before editing.")
            if guided:
                select_ports(config)
            if config["backend"] == "browser":
                if not guided and any(name not in attached for name in (DEFAULT_ACCOUNT, *named, account)):
                    config["chromium"] = chromium_path(config.get("chromium"))
                if guided and selected:
                    url = args.url or (config.get("url") if selected == DEFAULT_ACCOUNT else named.get(selected))
                    try:
                        url = sign_in(home, config, selected, url, True)
                        if url is None:
                            url = sign_in(home, config, selected, None, True)
                    except KeyboardInterrupt:
                        print("\n로그인을 중단했습니다. 저장된 계정은 그대로입니다.")
                        return
                    if selected == DEFAULT_ACCOUNT:
                        config["url"] = url
                    else:
                        named[selected] = url
                elif account != DEFAULT_ACCOUNT:
                    if MODEL == "duetomation" and not args.url and account not in named:
                        parser.error("Pass --url for the new account's private Duet channel.")
                    named[account] = args.url or named.get(account) or config["url"]
                urls = browser_urls(config.get("url"), named)
                config["url"] = urls.pop(DEFAULT_ACCOUNT)
                if urls:
                    config["browser_accounts"] = urls
                session_profiles(config)
            if config["backend"] == "gadget" and not config.get("gadget"):
                parser.error("Pass --gadget with the absolute paired Linux CLI path.")
            if (any(current.get(k) != config.get(k) for k in ("browser_accounts", "url", "aside_profiles", "chrome_profiles"))
                    and server.Ledger(home / "jobs.sqlite3").browser_busy()):
                parser.error("Finish or cancel pending browser work before changing the pool.")
            if current != config:
                write_config(home, config)
        connection_info(home, config)
        nudge_star_once(not current)
        if not guided:
            return
        if MODEL == "duetomation" and server.Ledger(home / "jobs.sqlite3").billing() == "blocked":
            choice = choose("Claude 공유 플랜 사용이 차단돼 있습니다.",
                            [("leave", "설정만 저장하고 종료"), ("allow", "공유 플랜 사용 승인 절차로 이동"),
                             ("blocked", "차단 상태로 서버 시작")])
            if choice == "leave":
                return
            if choice == "allow":
                run_server(["allow-claude-plan"])
        os.environ[MODEL.upper() + "_PORT"] = str(config["port"])
    if args.command == "login":
        if config["backend"] != "browser":
            parser.error("login is only for the browser backend.")
        if account != DEFAULT_ACCOUNT and account not in named:
            parser.error("Register the named profile with setup --account first.")
        if account != DEFAULT_ACCOUNT and args.url is not None:
            named[account] = args.url
        url = browser_urls(config.get("url"), named)[account]
        try:
            with server.instance(home):
                sign_in(home, config, account, url, False)
        except KeyboardInterrupt:
            pass
        return
    values = ["serve", "--api-product", "--keyless-chat",
              "--port", str(config["port"]), "--worker-port", str(config["worker_port"]),
              "--chat-wait", str(config["chat_wait"])]
    if args.dispatch_cap is not None:
        values += ["--duet-cap" if MODEL == "duetomation" else "--muse-cap", str(args.dispatch_cap)]
    if args.account_cap is not None:
        values += ["--account-cap", str(args.account_cap)]
    if config["backend"] == "browser":
        if all(name in attached for name in (DEFAULT_ACCOUNT, *config.get("browser_accounts", {}))):
            node_requirement()
            values.append("--browser-attached")
        else:
            values += ["--browser-chromium",
                       config["chromium"] if guided else browser_requirements(config.get("chromium"))]
        if config.get("url"):
            values += ["--browser-url", config["url"]]
        if args.headless:
            values.append("--browser-headless")
    elif config["backend"] == "gadget":
        if not config.get("gadget"):
            parser.error("Set up a paired --gadget executable first.")
        values += ["--muse-gadget", config["gadget"]]
    run_server(values)
