<div align="center">
  <img src="assets/avatar.png" alt="Codex & OpenCode Relay Castor" width="220" height="220" style="border-radius: 24px;" />
  <h1>Codex & OpenCode Relay Castor</h1>
  <p><strong>Antigravity 统一操控 Codex CLI 与 OpenCode CLI 的异步编排插件（Public 版）</strong></p>
</div>

这是一个面向 Antigravity（桌面端与 `agy` CLI）的独立异步编排插件：让 Antigravity 在受管 Git Worktree 中统一调度 **Codex CLI** 与 **OpenCode CLI**，提供零轮询自动唤醒、动态可调上下文窗口与轮次阈值、跨段 `HANDOFF.md` 平滑交接、中文监控面板与交互式安装向导。

> 本仓库为公开版本，**不包含**任何本地代理服务，也不绑定特定供应商或私有网关地址。

## 适配版本

| 组件 | 适配/验证版本 | 说明 |
|---|---|---|
| **Codex CLI** | `0.180.0` | 原生 `app-server` 双向事件流与进程级临时配置注入 |
| **OpenCode CLI** | `1.19.6` | 本地 `opencode serve` HTTP/SSE 事件流与会话管理 |
| **Python** | `3.11+` | 插件 MCP 服务与异步调度运行时 |

> 安装脚本会自动检测本机已安装的 `codex` / `opencode` / `python` 版本并给出兼容提示。

## 核心能力

1. **双 CLI 统一编排与隔离工作树**：每个派发任务独立对应 `task_id`、受管 Git Worktree 与异步会话生命周期，支持 `backend="codex"` 与 `backend="opencode"` 统一调用与零轮询自动唤醒。
2. **动态可调上下文窗口与轮次阈值**：默认沿用常用稳态配置（250K 上下文窗口 / 180K 提醒 / 225K 硬停交接），支持通过安装向导、`settings.json`、`relay_settings` 工具或环境变量随时动态调整。
3. **长任务平滑交接闭环**：临近轮数或上下文阈值时自动触发收口提示，在工作区写入 `HANDOFF.md` 并在同一工作树无缝开启下一段会话接续。
4. **推荐工程内置提示词**：按当前仓库技术栈、目标文件与任务类型动态拼装推荐工程规范，强调「定位根因 → 改代码 → 针对性测试 → 自主纠偏」。
5. **零修改本机配置**：所有运行参数均在进程级临时注入，绝不修改 `~/.codex/config.toml` 或 `~/.gemini/config/config.json`。
6. **双端监控与安全清理**：桌面端提供中文监控面板，CLI 端自动返回文本总览，验收后支持删大留轻的工作树与日志清理。

## 默认限制（均可动态修改）

| 参数 | 默认值 | 对应环境变量 | 说明 |
|---|---|---|---|
| `thresholds.hard_max_context_tokens` | `250000` (250K) | `RELAY_HARD_MAX_CONTEXT_TOKENS` / `RELAY_CONTEXT_WINDOW` | 默认上下文窗口上限 |
| `thresholds.steer_context_tokens` | `180000` (180K) | `RELAY_STEER_CONTEXT_TOKENS` | 软提醒与准备交接水位 |
| `thresholds.hard_interrupt_context_tokens` | `225000` (225K) | `RELAY_HARD_INTERRUPT_CONTEXT_TOKENS` | 硬停交接水位 |
| `provider_compaction_profiles.relay_compat.context_window` | `272000` (272K) | `RELAY_COMPAT_CONTEXT_WINDOW` | 支持原生压缩通道的窗口上限 |
| `provider_compaction_profiles.gemini.steer_context_tokens` | `170000` (170K) | `RELAY_OPENCODE_STEER_CONTEXT_TOKENS` | OpenCode / Gemini 软提醒水位 |
| `provider_compaction_profiles.gemini.hard_interrupt_context_tokens` | `210000` (210K) | `RELAY_OPENCODE_HARD_INTERRUPT_CONTEXT_TOKENS` | OpenCode / Gemini 硬停水位 |
| `thresholds.min_user_turns` | `2` | `RELAY_MIN_USER_TURNS` | 最少用户交互轮数 |
| `thresholds.min_assistant_turns` | `21` | `RELAY_MIN_ASSISTANT_TURNS` | 最少助手迭代轮数 |
| `thresholds.steer_handoff_turns` | `80` | `RELAY_STEER_HANDOFF_TURNS` | 软提醒交接轮数 |
| `thresholds.hard_interrupt_turns` | `92` | `RELAY_HARD_INTERRUPT_TURNS` | 硬停交接轮数 |
| `thresholds.hard_max_turns` | `100` | `RELAY_HARD_MAX_TURNS` | 单段最大轮数上限 |
| `compaction_mode` | `adaptive` | `RELAY_COMPACTION_MODE` | `adaptive` / `force_off` / `force_on` |

> 运行中也可直接调用 `relay_settings(updates={...})` 动态修改上述阈值与开关，无需重装插件。

## 交互式安装（推荐）

安装脚本内置问答式配置向导：会自动检测本机 `codex` / `opencode` / `python` 版本，询问你的使用偏好（目标 CLI、上下文窗口与阈值、轮次限制、压缩策略、清理前 `git push` 校验以及自定义补充需求），直接按回车即可采用默认值，并在确认后写入初始配置。

```powershell
# Windows (PowerShell 5.1 / 7+) — 交互式安装
powershell -ExecutionPolicy Bypass -File .\scripts\install.ps1

# 非交互模式（直接采用默认配置）
powershell -ExecutionPolicy Bypass -File .\scripts\install.ps1 -NonInteractive
```

```bash
# macOS / Linux — 交互式安装
bash ./scripts/install.sh

# 非交互模式（直接采用默认配置）
bash ./scripts/install.sh --non-interactive
```

## 文档与扩展

- 推荐内置提示词目录：[docs/CUSTOM_PROMPTS.md](docs/CUSTOM_PROMPTS.md)
- OpenCode CLI 与 Gemini 原生协议调用原理：[docs/GEMINI_OPENCODE_PRINCIPLES.md](docs/GEMINI_OPENCODE_PRINCIPLES.md)
- 编排工作流说明：[skills/relay-orchestrator/SKILL.md](skills/relay-orchestrator/SKILL.md)

## 插件校验与自动化测试

```powershell
agy plugin validate . --strict
python -m unittest discover -s .\tests -v
```
