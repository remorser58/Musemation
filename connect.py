"""Foreground bootstrap. No credential export, remote registration or inference."""
import argparse
from datetime import datetime, timezone
import http.client
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import webbrowser

import api_product
import client
import config
import host_os
import omp_profile
import server


MODEL, = server.MODELS
ENV = MODEL.upper()
ACCOUNT = "https://muse.ai/"


def valid_host(name):
    labels = name.split(".")
    return (len(name) <= 253 and len(labels) >= 2 and not labels[-1].isdigit()
            and all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", s)
                    for s in labels))


def cli():
    p = argparse.ArgumentParser(allow_abbrev=False, description="로컬 연결을 준비하고 전경에서 실행합니다.")
    action = p.add_mutually_exclusive_group()
    action.add_argument("--prepare", action="store_true", help="키와 설정 파일만 준비합니다.")
    action.add_argument("--check", action="store_true", help="모델 호출 없이 실행 중인 API를 확인합니다.")
    p.add_argument("--open", action="store_true", help="실행 시 공식 계정 페이지를 브라우저에서 엽니다.")
    p.add_argument("--omp-profile", action="store_true",
                   help="server.py omp-profile build로 만든 OMP 프로필을 작업마다 함께 전달합니다.")
    p.add_argument("--port", type=int, default=os.getenv(ENV + "_PORT"))
    p.add_argument("--worker-port", type=int, default=os.getenv(ENV + "_WORKER_PORT"))
    route = p.add_mutually_exclusive_group()
    route.add_argument("--host", type=str.lower, help="이미 운영 중인 HTTPS 프록시의 DNS 이름")
    route.add_argument("--muse-gadget", metavar="PATH", help="이미 페어링된 Linux 기기의 musegadget 절대 경로")
    a = p.parse_args()
    a.home = Path(os.getenv(ENV + "_HOME") or server.DEFAULT_HOME).expanduser().absolute()
    if a.port is None or (a.worker_port is None and not a.check):
        api_product.listener_ports(a, api_product.read_config(a.home))
    if a.open and (a.check or a.prepare):
        p.error("--open은 서버를 시작할 때만 사용하세요.")
    if not 1 <= a.port <= 65535:
        p.error("API 포트 범위는 1~65535입니다.")
    if a.check:
        if a.host is not None or a.muse_gadget is not None or a.omp_profile:
            p.error("--check에는 연결 설정을 지정하지 마세요.")
        return a
    if a.worker_port == a.port or not 1 <= a.worker_port <= 65535:
        p.error("별도의 작업자 포트를 1~65535에서 지정하세요.")
    if a.host is not None and not valid_host(a.host):
        p.error("스킴, 포트, 경로를 제외한 DNS 이름을 지정하세요.")
    if a.muse_gadget is not None and a.omp_profile:
        p.error("기기 경로는 텍스트만 받습니다. --omp-profile은 커넥터 경로에서 사용하세요.")
    if a.muse_gadget is not None and not (sys.platform.startswith("linux")
            and os.path.isabs(a.muse_gadget) and os.path.isfile(a.muse_gadget)
            and os.access(a.muse_gadget, os.X_OK)):
        p.error("이미 페어링된 Linux 기기에서 실행 가능한 musegadget 절대 경로가 필요합니다.")
    return a


def read_fragment(path):
    try:
        return host_os.read_private(path, 131072)[0]
    except host_os.NotPrivate as exc:
        raise SystemExit(str(exc)) from None


# Connector specs that earlier releases generated (0.2.0 through 0.7.0): the SHA-256 of each canonical form,
# with its host written as HOST. These, and what this release generates, are replaced without asking.
EARLIER = frozenset((
    "6b3a273ba8033664c85292b401dcc254196341c49137ff013eb545b69a91ae2f",
    "dd9cff0f9c392e4edd0945b0a89db9735ba035f12ff7ecb9c6ab20e2a613ca9a",
    "b93df424715fc7eea69ca81c490ff40de194ae30fb991878e8a42b960a4693bf",
    "cde49e92bb8819594729aca2c65f2a3008e8f8f390088f0bfc2a9cc3351ded8e",
    "46c58588f5a1355d36e787358bd68d7ef5ddf28b299d2c85f3ae42062ee1fd9f",
    "9f742c5098538ea11efd289a1931c0b2a63d279ee209d019907dc8af4b76e5b5",
    "1095068dbbd264c17644fcfe5e4ab9bf3db1567d3ee62310ce7b796c8b285777",
    "0972964d4cdf088f2f8b280d6feb5e3fe87776b20702bff12fdfcbc0fabcaadf",
    "f7bfc3e10dd9aef844dcc9328841634919c2a02f067762ee392f3bd5aefc427c",
    "b94e53e7e3404fec00c0fc0eb821916bee1f04a0fda5a501a282b288a1ad82df",
))


def canonical(spec, host=None):
    """Type-sensitive JSON of a spec, with its host replaced when one is given."""
    if host is not None:
        spec = {**spec, "servers": [{**spec["servers"][0], "url": "https://" + host}, *spec["servers"][1:]]}
    return json.dumps(spec, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def fragment_update(path, data, *, preserve=False, alternates=()):
    """Validate both files before writing either. Only generated values may change: the host, and a
    whole spec this release or an earlier one generated (alternates: the other forms this release
    makes). preserve keeps the saved host."""
    if not os.path.lexists(path):
        return True, None
    try:
        raw = read_fragment(path)
        old = client.decode(raw)
        forms = [data]
        if path.name != "omp.json":
            url = old["servers"][0]["url"]
            if not url.startswith("https://") or not valid_host(url[8:]):
                raise ValueError
            forms += list(alternates)
            if preserve:
                for form in forms:
                    form["servers"][0]["url"] = url
        if canonical(old) == canonical(data):
            return False, raw
        if path.name == "omp.json":
            env = old["mcpServers"][MODEL]["env"]
            if (not isinstance(env[ENV+"_HOME"], str) or not os.path.isabs(env[ENV+"_HOME"])
                    or not re.fullmatch("[0-9]{1,5}", env[ENV+"_PORT"])
                    or not 1 <= int(env[ENV+"_PORT"]) <= 65535):
                raise ValueError
            env.update(data["mcpServers"][MODEL]["env"])
            if canonical(old) != canonical(data):
                raise ValueError
        elif (canonical(old, "HOST") not in {canonical(form, "HOST") for form in forms}
              and hashlib.sha256(canonical(old, "HOST").encode()).hexdigest() not in EARLIER):
            raise ValueError
        return True, raw
    except (ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError):
        raise SystemExit(f"{path.name}이 변경되었거나 잘못된 형식입니다. 원본을 보존하고 중지합니다.") from None


def publish(path, data, previous):
    temp = tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", newline="\n", delete=False)
    try:
        with temp:
            json.dump(data, temp, ensure_ascii=False, indent=2)
            temp.write("\n")
            temp.flush()
            os.fsync(temp.fileno())
        if previous is None:
            os.link(temp.name, path)
        else:
            if read_fragment(path) != previous:
                raise SystemExit("설정이 변경되어 덮어쓰지 않았습니다.")
            host_os.replace_file(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)
    host_os.sync_folder(path.parent)


def prepare(home, host, profiled=False):
    if profiled:
        # Before anything is created: a missing or changed profile stops the whole setup.
        try:
            omp_profile.load(str(home))
        except omp_profile.ProfileError as exc:
            raise SystemExit(str(exc)) from None
    server.private(home)
    lock = home / "server.lock"
    with server.instance(home):
        path = home / "jobs.sqlite3"
        staging = omp_profile.STAGING
        files = {f.name for f in home.iterdir() if not (f.name.startswith(staging[0]) and f.name.endswith(staging[1]))}
        files -= {lock.name, omp_profile.FILE}
        required = {path.name} | {name + ".key" for name in server.KEYS}
        if files and not required <= files:
            raise SystemExit("기존 키 또는 작업 기록이 누락됐습니다. 원본을 복원하세요.")
        db = server.Ledger(path, create=not files)
        server.keys(home, create=not files)
        with db.tx(read_only=True) as conn:
            if conn.execute("SELECT 1 FROM jobs WHERE state IN ('queued','offered','running') LIMIT 1").fetchone():
                raise SystemExit("미완료 작업이 있어 중지합니다. 기존 작업의 상태를 먼저 확인하세요.")
        omp = home / "omp.json", config.omp()
        spec = home / "connector.openapi.json", config.connector(host or "connector.example.com", skills=profiled)
        other = config.connector(host or "connector.example.com", skills=not profiled)
        change_omp, old_omp = fragment_update(*omp)
        change_spec, old_spec = fragment_update(*spec, preserve=host is None, alternates=[other])
        if change_omp:
            publish(*omp, old_omp)
        if change_spec:
            publish(*spec, old_spec)
        if host is None and old_spec is not None:
            print("기존 커넥터 명세를 보존했습니다." if not change_spec else "저장된 호스트로 커넥터 명세를 갱신했습니다.",
                  "저장된 호스트는 이번 실행에 적용하지 않습니다.", spec[0])
        elif host is not None:
            print("커넥터 명세", spec[0])
        else:
            print("예시용 명세", spec[0])
        return not files


def seen(value):
    if value is None:
        return "기록 없음"
    if type(value) is not int or value < 0:
        raise ValueError
    return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="seconds")


def check():
    port, token = client.owner_config()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", "/v1/capabilities", headers={"Authorization":"Bearer " + token})
        res = conn.getresponse()
        if res.status != 200 or res.headers.get_content_type() != "application/json":
            raise ValueError
        raw = res.read(65537)
        if len(raw) > 65536:
            raise ValueError
        cap = client.decode(raw)
    finally:
        conn.close()
    mode = cap["transport"][MODEL]
    if (cap["fallback"] is not False or cap["transport"] != {MODEL:mode}
            or mode not in ("connector", "gadget")):
        raise ValueError
    evidence = cap.get("connection", {})
    if evidence.get("transport", mode) != mode:
        raise ValueError
    last_worker = seen(evidence.get("worker_seen_at"))
    last_reply = seen(evidence.get("reply_seen_at"))
    print(f"{MODEL} 로컬 API 응답 확인 ({mode})")
    print(f"마지막 작업자 접속  {last_worker}\n마지막 응답 기록    {last_reply}")
    print("이 기록만으로 현재 로그인, 원격 추론 또는 차감 내역을 확인할 수 없습니다.")


def main():
    host_os.utf8_streams()
    args = cli()
    os.environ[ENV+"_PORT"] = str(args.port)
    if args.check:
        check()
        return
    os.umask(0o077)
    home = args.home
    first_setup = prepare(home, args.host, args.omp_profile)
    print("OMP 설정 조각", home / "omp.json")
    print("계정 확인", ACCOUNT)
    print("Muse 앱의 실제 사용량과 추가 토큰 차감은 계정에서 확인하세요.")
    if first_setup:
        api_product.nudge_star_once(True)
    opts = ["serve", "--require-idle", "--port", str(args.port), "--worker-port", str(args.worker_port)]
    if args.omp_profile:
        opts.append("--omp-profile")
        print("작업마다 OMP 프로필과 skill_read를 함께 제공합니다.")
    if args.muse_gadget:
        opts += ["--muse-gadget", args.muse_gadget]
        print("이미 페어링된 Linux 기기에서만 사용하세요. 요청 시 Muse 사용량이 발생할 수 있습니다.")
    if not args.muse_gadget:
        if args.host:
            opts += ["--public-host", args.host]
            print(f"HTTPS 프록시에서 작업자 포트 {args.worker_port}만 연결하세요.")
            print(f"원격 MCP  https://{args.host}/mcp")
            print("보안 인증란에만 사용할 작업자 키 파일", home / (MODEL + ".key"))
        else:
            print("기존 HTTPS 프록시가 있으면 --host 옵션에 본인 도메인을 지정하세요.")
        print("커넥터는 앱에서 별도 등록하고 작업을 직접 가져오도록 요청해야 합니다.")
    if args.prepare:
        print("준비 완료. 서버 실행과 계정 연결은 별도입니다.")
        return
    if args.open and not webbrowser.open(ACCOUNT, new=2):
        print("브라우저에서 위 계정 주소를 직접 여세요.")
    check_command = host_os.command("-B", "connect.py", "--check", "--port", str(args.port))
    print(f"종료는 Ctrl+C, 상태 확인은 {check_command}", flush=True)
    sys.argv = [server.__file__, *opts]
    server.main()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except (OSError, RuntimeError, sqlite3.Error, ValueError, KeyError, OverflowError,
            TypeError, AttributeError, client.ClientError, http.client.HTTPException, webbrowser.Error):
        raise SystemExit("연결 실패. 저장소 권한, 키, 포트와 로컬 API 상태를 확인하세요.") from None
