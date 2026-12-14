# Musemation (Muse2api) — プロジェクト概要

[English](README.en.md) | **日本語** | [한국어](README.ko.md) | [简体中文](README.zh-CN.md)

このページは概要であり、全文の翻訳ではありません。詳しいコマンドと現在の動作は、リンク先の主要ドキュメント（`README.md`、`API.md`、`OPERATIONS.md`）を参照してください。

Musemation（Muse2api、韓国語別名：`뮺동화`・`뮺쫀쿠`・`뮺2api`）は、macOS と Linux 向けに Meta Muse をローカルの OpenAI 互換 HTTP API、CLI、stdio MCP サーバーとして提供する、外部依存なしの Python ゲートウェイです。

## 主な内容

- **Muse2api ローカル HTTP ゲートウェイ (`python3 muse2api.py`)**: ループバック上の `http://127.0.0.1:8089/v1` で `/v1/models`、`/v1/chat/completions`、`/v1/responses` を提供し、モデル ID `muse2api` と `musemation`、およびアカウント別の分離されたブラウザーアカウントプールに対応します。
- **コネクター・CLI・stdio MCP (`client.py`)**: 複数ワーカーのコネクター配信、ローカル stdio MCP 連携、権限制御付きワークスペースの読み取り・検索・編集・コマンド実行ツール（[WORKSPACE.md](../../WORKSPACE.md)）、オプションの Linux デバイス連携（`--backend gadget`）を備えています。

## はじめに

macOS または Linux 上の Python 3.10 以降（サーバー側の外部 Python パッケージ不要）と、ブラウザーモード用の Node.js 22 以降および Chrome / Chromium が必要です。対話型セットアップは `python3 muse2api.py`、自動化では `python3 -B muse2api.py setup`、`login`、`serve` を実行してください。ローカルの所有者認証キーは `~/.musemation/owner.key` に保存されます。

## 対応範囲と制限

- macOS と Linux のみ対応しています（Windows は非対応です）。
- ブラウザーモードは専用の分離プロファイルを使用し（個人ブラウザーの Cookie は読み込まず）、リクエストは Meta Muse にのみ送信されます。
- 完了したテキスト応答を JSON または SSE で返します（リアルタイムのトークンストリーミングではありません）。ツール呼び出し、画像入力、トークン使用量、サーバー側 `previous_response_id` 連携は事前に拒否されます。

## よくある質問

### 標準の OpenAI SDK クライアントで動作しますか？

はい。`base_url="http://127.0.0.1:8089/v1"`、`~/.musemation/owner.key` の API キー、モデル名 `muse2api` または `musemation` を指定すれば利用できます。`openai` パッケージはクライアント側のみで使用します。

### `muse2api.py` ブラウザーモードとコネクター / MCP モードの使い分けは？

分離されたブラウザープロファイル経由で直接 OpenAI 互換のテキスト API を使う場合は `python3 muse2api.py` を使います。複数ワーカー配信、OMP プロファイル、ジョブ単位のワークスペース権限付与が必要な場合は `--backend connector` と `client.py` / stdio MCP を利用してください。

## 関連ドキュメント

- [README](../../README.md)
- [API contract and client examples](../../API.md)
- [Operations (install, restart, recovery)](../../OPERATIONS.md)
- [Workspace tools and permission levels](../../WORKSPACE.md)
- [Third-party notices](../../THIRD_PARTY_NOTICES.md)
- [License](../../LICENSE)
- [Duetomation · Duet2api (듓동화)](https://github.com/remorser58/Duetomation) — Claude Duet 接続プロジェクト
- [Dotomation (닷동화)](https://github.com/remorser58/dotomation) — Dots エージェント連携ツール
- [Gemination (제미네이션)](https://github.com/remorser58/gemination) — Gemini Web とローカル MCP コネクター
