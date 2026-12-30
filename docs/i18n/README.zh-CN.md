# Musemation (Muse2api) — 项目概览

[English](README.en.md) | [日本語](README.ja.md) | [한국어](README.ko.md) | **简体中文**

本页是项目概览，不是完整翻译。详细命令与当前行为请以链接的主要文档（`README.md`、`API.md`、`OPERATIONS.md`）为准。

Musemation（Muse2api，韩文别名：`뮺동화`、`뮺쫀쿠`、`뮺2api`）是一个适用于 Windows、macOS 和 Linux 的 Python 网关，为 Meta Muse 提供本地 OpenAI 兼容 HTTP API、CLI 和 stdio MCP 服务器。

## 主要内容

- **Muse2api 本地 HTTP 网关 (`muse2api.py`)**　在回环地址 `http://127.0.0.1:8089/v1` 提供 `/v1/models`、`/v1/chat/completions` 和 `/v1/responses`，支持 `muse2api` 与 `musemation` 模型 ID 及按账号隔离的浏览器池。
- **连接器、CLI 和 stdio MCP（`client.py`）**　支持多工作节点调度、本地 stdio MCP 集成，以及用于读取、搜索、编辑和执行命令的[工作区工具](../../WORKSPACE.md)。

## 开始使用

Windows、macOS 和 Linux 均需安装 Python 3.10 或更高版本。服务端无需第三方 Python 包。浏览器模式还需要 Node.js 22 或更高版本，使用 Aside 时也一样。使用独立配置文件时，请安装 Chrome 或 Chromium。Windows 也可使用 Microsoft Edge。

**Windows** 请在仓库根目录或解压后的发布目录中打开 PowerShell。第一行将当前会话中与外部程序之间的管道文本编码设为 UTF-8。

```powershell
$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
python --version
node --version
python muse2api.py
```

**macOS 和 Linux** 请在相同目录下运行 `python3 muse2api.py`。下文命令在 Windows 上使用 `python`，在 macOS 和 Linux 上使用 `python3`。

可按交互提示配置，也可在 `python muse2api.py` 或 `python3 muse2api.py` 后逐个添加子命令以跳过菜单。先执行 `setup`，再运行 `login`。在官方网站登录后，回到终端按 Ctrl+C 结束登录流程。最后运行 `serve` 启动服务。

所有者密钥保存在 `~/.musemation/owner.key`。请让程序在源码目录之外创建私有状态目录。Windows 通过 `$HOME\.musemation` 的访问控制列表（ACL）将访问权限限定为当前用户、SYSTEM 和 Administrators。macOS 和 Linux 上目录的权限为 `0700`，密钥文件为 `0600`。

**可选的 CLI 安装**　保持服务运行，在同一目录另开一个 PowerShell 窗口，按上文设置 UTF-8。以下命令会安装 `muse.cmd`，并通过返回的路径运行它。

```powershell
$launcher = (python -B muse2cli.py install-cli --json | ConvertFrom-Json).path
& $launcher status --json
```

在 macOS 和 Linux 上运行 `python3 -B muse2cli.py install-cli --json`，默认会安装到 `~/.local/bin/muse`。

## 支持范围与限制

- 三个平台的连接器均支持按任务授权文件操作。隔离的命令执行（`--allow-write --allow-exec`）仅适用于沙盒可用的 macOS。
- `--backend gadget` 仅适用于已通过官方 SDK 配对的 Linux 设备，无法访问工作区。
- 浏览器模式只向 Meta Muse 发送请求。独立配置文件不会导入个人浏览器的 Cookie。Windows、macOS 和 Linux 均可使用现有的 Aside 配置文件。保持其窗口打开，用 `aside host profiles` 查询 ID，再通过 `setup --aside-profile ID` 指定它。复用现有 Chrome 配置文件（`--chrome-profile`）依赖 Apple Events，仅限 macOS。
- 文本回复完成后以 JSON 或 SSE 返回，不提供实时逐 token 流式输出或用量统计。工具调用、图片输入和通过 `previous_response_id` 在服务端续接对话的请求会在发送前被拒绝。

## 常见问题

### 能否直接使用标准 OpenAI SDK 客户端？

可以。将 `base_url` 设为 `http://127.0.0.1:8089/v1`，使用 `~/.musemation/owner.key` 中的密钥并指定模型 `muse2api` 或 `musemation` 即可。`openai` 包仅作客户端侧可选依赖。

### 何时使用 `muse2api.py` 浏览器模式，何时使用连接器 / MCP 模式？

通过独立配置文件直接发送 OpenAI 兼容文本请求时，请使用浏览器模式。多工作节点调度可选 `--backend connector`。需要 OMP 配置或工作区时，请为 `server.py serve` 指定 `--omp-profile` 或 `--workspace`，再用 `client.py` 或 stdio MCP 提交任务。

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
