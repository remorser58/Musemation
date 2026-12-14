# Musemation (Muse2api) — 项目概览

[English](README.en.md) | [日本語](README.ja.md) | [한국어](README.ko.md) | **简体中文**

本页是项目概览，不是完整翻译。详细命令与当前行为请以链接的主要文档（`README.md`、`API.md`、`OPERATIONS.md`）为准。

Musemation（Muse2api，韩文别名：`뮺동화`、`뮺쫀쿠`、`뮺2api`）是一个适用于 macOS 和 Linux 的零外部 Python 依赖网关，将 Meta Muse 暴露为本地 OpenAI 兼容 HTTP API、CLI 和 stdio MCP 服务器。

## 主要内容

- **Muse2api 本地 HTTP 网关 (`python3 muse2api.py`)**：在回环地址 `http://127.0.0.1:8089/v1` 提供 `/v1/models`、`/v1/chat/completions` 和 `/v1/responses`，支持 `muse2api` 与 `musemation` 模型 ID 及按账号隔离的浏览器池。
- **连接器、CLI 与 stdio MCP (`client.py`)**：支持多工作节点连接器调度、本地 stdio MCP 集成、按任务授权的受限工作区读取/搜索/编辑/命令执行工具（[WORKSPACE.md](../../WORKSPACE.md)），以及可选的已配对 Linux 设备路径（`--backend gadget`）。

## 开始使用

需要 macOS 或 Linux 上的 Python 3.10+（服务端无需第三方 Python 包），浏览器模式另需 Node.js 22+ 与 Chrome/Chromium。在仓库根目录运行 `python3 muse2api.py` 进行交互式配置，或使用 `python3 -B muse2api.py setup`、`login`、`serve` 实现自动化。本地所有者认证密钥位于 `~/.musemation/owner.key`。

## 支持范围与限制

- 仅支持 macOS 和 Linux（不支持 Windows）。
- 浏览器模式使用独立隔离配置文件（不会导入个人浏览器 Cookie），且请求仅发送至 Meta Muse。
- 文本回复在完成后以 JSON 或 SSE 返回（非实时逐 token 流式输出）；工具调用、图像输入、token 用量统计和服务端 `previous_response_id` 串联会被提前拒绝。

## 常见问题

### 能否直接使用标准 OpenAI SDK 客户端？

可以。将 `base_url` 设为 `http://127.0.0.1:8089/v1`，使用 `~/.musemation/owner.key` 中的密钥并指定模型 `muse2api` 或 `musemation` 即可。`openai` 包仅作客户端侧可选依赖。

### 何时使用 `muse2api.py` 浏览器模式，何时使用连接器 / MCP 模式？

需要通过隔离浏览器配置文件直接发起 OpenAI 兼容文本请求时使用 `python3 muse2api.py`。需要多连接器账号调度、OMP 配置文件或按任务授权本地工作区访问时，请使用 `--backend connector` 与 `client.py` / stdio MCP。

## 相关文档

- [README](../../README.md)
- [API contract and client examples](../../API.md)
- [Operations (install, restart, recovery)](../../OPERATIONS.md)
- [Workspace tools and permission levels](../../WORKSPACE.md)
- [Third-party notices](../../THIRD_PARTY_NOTICES.md)
- [License](../../LICENSE)
- [Duetomation · Duet2api (듓동화)](https://github.com/remorser58/Duetomation) — Claude Duet 连接项目
- [Dotomation (닷동화)](https://github.com/remorser58/dotomation) — Dots 智能体协作工具
- [Gemination (제미네이션)](https://github.com/remorser58/gemination) — Gemini Web 与本地 MCP 连接器
