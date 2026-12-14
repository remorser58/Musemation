# Musemation (Muse2api) — 프로젝트 개요

[English](README.en.md) | [日本語](README.ja.md) | **한국어** | [简体中文](README.zh-CN.md)

이 문서는 프로젝트 개요이며 전체 번역이 아닙니다. 자세한 명령과 현재 동작은 연결된 주요 문서(`README.md`, `API.md`, `OPERATIONS.md`)를 확인하세요.

Musemation(Muse2api·뮺동화·뮺쫀쿠·뮺2api)은 macOS와 Linux에서 Meta Muse를 로컬 OpenAI 호환 HTTP API, CLI, stdio MCP 서버로 연결하는 무의존성 Python 게이트웨이입니다.

## 제공하는 기능

- **Muse2api 로컬 HTTP 게이트웨이 (`python3 muse2api.py`)**: 루프백 `http://127.0.0.1:8089/v1`에서 `/v1/models`, `/v1/chat/completions`, `/v1/responses`를 제공하며 모델 ID `muse2api`와 `musemation`, 계정별 격리 브라우저 풀을 지원합니다.
- **커넥터·CLI·stdio MCP (`client.py`)**: 다중 작업자 커넥터 배정, 로컬 stdio MCP 연동, 작업별 승인 기반 로컬 폴더 읽기·검색·수정·명령 실행 도구([WORKSPACE.md](../../WORKSPACE.md)), 선택형 페어링 Linux 기기 경로(`--backend gadget`)를 제공합니다.

## 시작하기

macOS 또는 Linux의 Python 3.10 이상(서버용 외부 Python 패키지 불필요)과 브라우저 모드용 Node.js 22 이상 및 Chrome/Chromium이 필요합니다. 저장소 루트에서 `python3 muse2api.py`를 실행하거나 자동화용 `python3 -B muse2api.py setup`, `login`, `serve`를 사용하세요. 로컬 소유자 인증 키는 `~/.musemation/owner.key`에 저장됩니다.

## 지원 범위와 제약

- macOS와 Linux만 지원합니다(Windows 미지원).
- 브라우저 모드는 개인 브라우저 쿠키를 가져오지 않는 전용 격리 프로필을 사용하며 요청은 Meta Muse에만 전송합니다.
- 완료된 텍스트 답변을 저장한 뒤 JSON 또는 SSE로 반환합니다(실시간 토큰 스트림 아님). 도구 호출, 이미지 입력, 토큰 사용량, 서버 체이닝 `previous_response_id`는 먼저 거절합니다.

## 자주 묻는 질문

### 일반 OpenAI SDK 클라이언트에서 바로 쓸 수 있나요?

네. `base_url="http://127.0.0.1:8089/v1"`, `~/.musemation/owner.key`의 키, 모델 `muse2api` 또는 `musemation`으로 연결할 수 있습니다. `openai` 패키지는 클라이언트 측 선택 의존성으로만 사용합니다.

### `muse2api.py` 브라우저 모드와 커넥터 / MCP 모드는 언제 구분해 쓰나요?

격리된 브라우저 프로필로 OpenAI 호환 텍스트 요청을 직접 보낼 때는 `python3 muse2api.py`를 사용하세요. 여러 커넥터 계정 배정, OMP 프로필, 작업별 작업 폴더 권한 부여가 필요할 때는 `--backend connector`와 `client.py` / stdio MCP를 사용합니다.

## 관련 문서

- [README](../../README.md)
- [API contract and client examples](../../API.md)
- [Operations (install, restart, recovery)](../../OPERATIONS.md)
- [Workspace tools and permission levels](../../WORKSPACE.md)
- [Third-party notices](../../THIRD_PARTY_NOTICES.md)
- [License](../../LICENSE)
- [Duetomation · Duet2api (듓동화)](https://github.com/remorser58/Duetomation) — Claude Duet 연결 프로젝트
- [Dotomation (닷동화)](https://github.com/remorser58/dotomation) — Dots 에이전트 협업 도구
- [Gemination (제미네이션)](https://github.com/remorser58/gemination) — Gemini Web 및 로컬 MCP 커넥터
