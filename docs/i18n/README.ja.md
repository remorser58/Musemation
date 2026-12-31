# Musemation (Muse2api) — プロジェクト概要

[English](README.en.md) | **日本語** | [한국어](README.ko.md) | [简体中文](README.zh-CN.md)

このページは概要であり、全文の翻訳ではありません。詳しいコマンドと現在の動作は、リンク先の主要ドキュメント（`README.md`、`API.md`、`OPERATIONS.md`）を参照してください。

Musemation（Muse2api、韓国語別名：`뮺동화`・`뮺쫀쿠`・`뮺2api`）は、Windows、macOS、Linux 向けに Meta Muse をローカルの OpenAI 互換 HTTP API、CLI、stdio MCP サーバーとして提供する、Python 標準ライブラリを使ったゲートウェイです。

## 主な内容

- **Muse2api ローカル HTTP ゲートウェイ (`muse2api.py`)**　ループバック上の `http://127.0.0.1:8089/v1` で `/v1/models`、`/v1/chat/completions`、`/v1/responses` を提供し、モデル ID `muse2api` と `musemation`、およびアカウント別の分離されたブラウザープロファイルに対応します。
- **コネクター・CLI・stdio MCP（`client.py`）**　複数のワーカーへのジョブの割り当て、ローカル stdio MCP 連携、読み取り・検索・編集・コマンド実行用の[ワークスペースツール](../../WORKSPACE.md)を提供します。

## はじめに

Windows、macOS、Linux で Python 3.10 以降を使用します。サーバー側に外部 Python パッケージは不要です。ブラウザーモードでは Aside を使う場合も Node.js 22 以降が必要です。専用プロファイルを使う場合は Chrome または Chromium をインストールしてください。Windows では Microsoft Edge も使えます。

**Windows** ではリポジトリのルートか、配布 ZIP を展開したフォルダーで PowerShell を開きます。最初の行で、このセッションの外部コマンドとの入出力を UTF-8 に設定します。

```powershell
$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
python --version
node --version
python muse2api.py
```

**macOS と Linux** では同じフォルダーで `python3 muse2api.py` を実行します。以下の例では Windows なら `python`、macOS と Linux なら `python3` を使用してください。

対話形式で設定するか、`python muse2api.py` または `python3 muse2api.py` の後ろに次のサブコマンドを一つずつ指定してください。まず `setup` を実行します。次に `login` で公式ページにログインし、端末で Ctrl+C を押して終了します。最後に `serve` でサーバーを起動します。

所有者用の認証キーは `~/.musemation/owner.key` に保存されます。状態保存用のフォルダーはソースの外にプログラムが作成します。Windows では `$HOME\.musemation` の ACL でアクセスを実行ユーザー、SYSTEM、Administrators に限定します。macOS と Linux ではフォルダーの権限を `0700`、キーを `0600` にします。

**CLI のインストール（任意）**　サーバーを起動したまま、同じフォルダーでもう一つ PowerShell を開き、上記と同じように UTF-8 を設定します。次のコマンドで `muse.cmd` をインストールし、返されたパスから実行します。

```powershell
$launcher = (python -B muse2cli.py install-cli --json | ConvertFrom-Json).path
& $launcher status --json
```

macOS と Linux で `python3 -B muse2cli.py install-cli --json` を実行すると、既定では `~/.local/bin/muse` が作成されます。

## 対応範囲と制限

- コネクターのファイル操作は 3 つの OS すべてでジョブごとに許可できます。隔離されたコマンド実行（`--allow-write --allow-exec`）はサンドボックスが動作する macOS 専用です。
- `--backend gadget` は公式 SDK でペアリング済みの Linux デバイス専用です。ワークスペースにはアクセスできません。
- ブラウザーモードの送信先は Meta Muse のみです。専用プロファイルには個人用ブラウザーの Cookie を取り込みません。Windows、macOS、Linux では既存の Aside プロファイルも使えます。ウィンドウを開いたまま、`aside host profiles` で取得した ID を `setup --aside-profile ID` に指定します。既存の Chrome プロファイルへの接続（`--chrome-profile`）は Apple Events を使うため macOS 専用です。
- 完成したテキスト応答を JSON または SSE で返します。リアルタイムのトークン配信や使用量の集計には対応していません。ツール呼び出し、画像入力、`previous_response_id` によるサーバー側の会話の継続は送信前に拒否されます。

## よくある質問

### 標準の OpenAI SDK クライアントで動作しますか？

はい。`base_url="http://127.0.0.1:8089/v1"`、`~/.musemation/owner.key` の API キー、モデル名 `muse2api` または `musemation` を指定すれば利用できます。`openai` パッケージはクライアント側のみで使用します。

### `muse2api.py` ブラウザーモードとコネクター / MCP モードの使い分けは？

分離したプロファイルで OpenAI 互換のテキスト API を直接使う場合はブラウザーモードを選びます。複数のコネクターワーカーには `--backend connector` を使用します。OMP プロファイルや作業フォルダーが必要な場合は `server.py serve` に `--omp-profile` や `--workspace` を指定し、`client.py` または stdio MCP からジョブを送信します。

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
