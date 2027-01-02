<div align="center">
  <img src="assets/avatar.png" alt="Codex & OpenCode Relay Castor" width="220" height="220" style="border-radius: 24px;" />
  <h1>Codex & OpenCode Relay Castor</h1>
  <p><strong>Antigravity 统一操控 Codex CLI 与 OpenCode CLI 的异步编排插件</strong></p>
</div>

这是一个面向 Antigravity（桌面端与 `agy` CLI）的独立异步编排插件：让 Antigravity 在受管 Git Worktree 中统一调度 **Codex CLI** 与 **OpenCode CLI**，提供零轮询自动唤醒、云端动态规则自动拉取与零重启热重载、进程级上下文窗口自适应注入、跨段 `HANDOFF.md` 平滑交接、中文监控面板与交互式安装向导。

## 适配版本

| 组件 | 适配/验证版本 | 说明 |
|---|---|---|
| **Codex CLI** | `0.180.0` | 原生 `app-server` 双向事件流与进程级临时配置注入 |
| **OpenCode CLI** | `1.19.6` | 本地 `opencode serve` HTTP/SSE 事件流与会话管理 |
| **Python** | `3.11+` | 插件 MCP 服务与异步调度运行时 |

> 安装脚本会自动检测本机已安装的 `codex` / `opencode` / `python` 版本并给出兼容提示。

## 核心能力

1. **双 CLI 统一编排与隔离工作树**：每个派发任务独立对应 `task_id`、受管 Git Worktree 与异步会话生命周期，支持 `backend="codex"` 与 `backend="opencode"` 统一调用与零轮询自动唤醒。
2. **云端动态规则自动拉取与零重启热重载**：内置 `mcp/cloud_rules.py` 每 5 分钟通过 ETag 条件请求自动拉取 `rules/cloud_rules.json`（GitHub Raw + jsDelivr 双源直连兜底），经严格白名单与单调性校验后零重启热重载；新开的 Codex / OpenCode CLI 进程自动注入最新上下文窗口，运行中的长任务也会即时切换最新交接水位。
3. **动态可调上下文窗口与 80% 安全冗余交接**：默认采用 <!-- cloud-rules:readme-limits-summary -->400K 上下文窗口 / 320K 80% 提醒 / 368K 92% 硬停；104~120 轮（上限 130 轮 / 140 次调用，黄金区 75–130 轮）<!-- /cloud-rules:readme-limits-summary -->，且默认所有供应商统一禁用原生上下文压缩（`compaction_mode: "force_off"`），临近水位自动写入 6 段式脱敏 `HANDOFF.md` 原地接续。
4. **推荐工程内置提示词**：按当前仓库技术栈、目标文件与任务类型动态拼装推荐工程规范，强调「定位根因 → 改代码 → 针对性测试 → 自主纠偏」。
5. **零修改本机配置**：所有运行参数（含动态上下文窗口与禁压缩参数）均在进程级临时注入，绝不修改 `~/.codex/config.toml`、`~/.config/opencode/opencode.json` 或 `~/.gemini/config/config.json`。
6. **双端监控与安全清理**：桌面端提供中文监控面板（含云端规则状态与一键拉取按钮），CLI 端自动返回文本总览，验收后支持删大留轻的工作树与日志清理。

## 工具清单与使用时机

> **运行中（`running`）与非运行态的区别**：任务还在运行时不能调 `relay_resume`（会被拒绝），需要实时插话/纠偏/提前收尾请用 **`relay_steer`**；等回合结束后再调 **`relay_resume`** 开启新一轮用户交互（增加 `user_turns`）。

| 工具 | 适用状态 | 说明 |
| --- | --- | --- |
| `relay_dispatch` | 新建 / 交接新段 | 异步派发任务（支持 `codex` / `opencode` / `auto` 后端、`host_isolated` / `docker_sandbox` 执行模式、`permission_mode`、`fast_mode`、`low_cpu_mode`、`enable_websockets`、交接链与降智重开参数）。 |
| `relay_resume` | 非运行中 | 在同一会话异步发送审查意见或测试续接指令（增加 `user_turns`）；已达交接/熔断线时自动拦截并引导改用 `relay_dispatch`。 |
| `relay_steer` | 运行中（`running`） | 通过原生 `turn/steer` 毫秒级注入实时指令（中途纠偏、补充约束或提前触发写 `HANDOFF.md`），不新建 `relay_resume` 用户轮。 |
| `relay_cancel` | 运行中（`running`） | 通过原生 `turn/interrupt` 立即中止正在运行的任务。 |
| `relay_status` | 任意（仅按需） | 非阻塞查看任务状态、轮数、上下文水位、缓存命中率与交接链（严禁轮询）。 |
| `relay_monitor` | 任意 | 桌面端打开汉化「Relay 监控面板」；CLI 自动返回中文纯文本总览表。 |
| `relay_worktree_status` | 任意 | 查看受管 Git 工作树路径、分支、未提交变更、远端 `git push` 状态及磁盘体积。 |
| `relay_cleanup_worktree` | 已结束 / 已验收 | 清理指定任务工作树、临时分支与过程大日志（默认 `compact` 保留轻量 `meta.json` 与遥测汇总）。 |
| `relay_cleanup_stale` | 批量维护 | 批量扫描并清理历史残留工作树与大日志（默认 `dry_run=true` 先预览）。 |
| `relay_settings` | 配置管理 | 读取或更新插件配置（供应商关键词、降智监测与本地 SMTP 告警、工作树自动清理、沙箱防锁死、动态交接、双底线保底等）；传 `test_smtp=true` 测试邮件连通性。 |
| `relay_feedback` | 验收收尾 | 记录任务验收评分（1~5）、结论与备注，并同步轻量遥测汇总。 |

## 默认限制（云端自动热重载，亦可本地动态修改）

<!-- cloud-rules-block:readme-limits-table -->
| 参数 | 默认值 | 对应环境变量 | 说明 |
|---|---|---|---|
| `thresholds.hard_max_context_tokens` | `400000` (400K) | `RELAY_HARD_MAX_CONTEXT_TOKENS` / `RELAY_CONTEXT_WINDOW` | 默认上下文窗口上限（云端规则自动热重载） |
| `thresholds.steer_context_tokens` | `320000` (320K) | `RELAY_STEER_CONTEXT_TOKENS` | 80% 安全冗余软提醒与准备交接水位 |
| `thresholds.hard_interrupt_context_tokens` | `368000` (368K) | `RELAY_HARD_INTERRUPT_CONTEXT_TOKENS` | 92% 软停红线交接水位 |
| `provider_compaction_profiles.relay_compat.context_window` | `272000` (272K) | `RELAY_COMPAT_CONTEXT_WINDOW` | 兼容通道上下文窗口上限（按 217K/250K 交接） |
| `provider_compaction_profiles.gemini.steer_context_tokens` | `800000` (800K) | `RELAY_OPENCODE_STEER_CONTEXT_TOKENS` | OpenCode / Gemini 软提醒水位（窗口 1M） |
| `provider_compaction_profiles.gemini.hard_interrupt_context_tokens` | `850000` (850K) | `RELAY_OPENCODE_HARD_INTERRUPT_CONTEXT_TOKENS` | OpenCode / Gemini 硬停水位 |
| `thresholds.min_user_turns` | `2` | `RELAY_MIN_USER_TURNS` | 最少用户交互轮数 |
| `thresholds.min_assistant_turns` | `21` | `RELAY_MIN_ASSISTANT_TURNS` | 最少助手迭代轮数 |
| `thresholds.steer_handoff_turns` | `104` | `RELAY_STEER_HANDOFF_TURNS` | 80% 安全冗余软提醒交接轮数 |
| `thresholds.hard_interrupt_turns` | `120` | `RELAY_HARD_INTERRUPT_TURNS` | 92% 软停交接轮数 |
| `thresholds.hard_max_turns` | `130` | `RELAY_HARD_MAX_TURNS` | 单段最大助手轮数硬上限 |
| `thresholds.steer_handoff_calls` | `112` | `RELAY_STEER_HANDOFF_CALLS` | 80% 安全冗余软提醒调用次数 |
| `thresholds.hard_interrupt_calls` | `129` | `RELAY_HARD_INTERRUPT_CALLS` | 92% 软停调用次数 |
| `thresholds.hard_max_calls` | `140` | `RELAY_HARD_MAX_CALLS` | 单段最大调用次数硬上限 |
| `thresholds.golden_bonus_min_turns` ~ `max` | `75` ~ `130` | — | 黄金加分区间（区间内 +10%，每场一次，不刻意凑轮） |
| `compaction_mode` | `force_off` | `RELAY_COMPACTION_MODE` | 默认所有供应商统一禁用原生压缩（可切换 `adaptive` / `force_on`） |
<!-- /cloud-rules-block:readme-limits-table -->

> 运行中也可直接调用 `relay_settings(sync_cloud_rules=true)` 立即拉取最新云端规则，或通过 `relay_settings(updates={...})` 动态修改上述阈值与开关，无需重装或重启插件。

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
- 云端动态规则自动巡检与同步提示词：[docs/MUSE_MONITOR_PROMPT.md](docs/MUSE_MONITOR_PROMPT.md)
- 编排工作流说明：[skills/relay-orchestrator/SKILL.md](skills/relay-orchestrator/SKILL.md)

## 插件校验与自动化测试

```powershell
agy plugin validate . --strict
python scripts/validate_cloud_rules.py rules/cloud_rules.json
python scripts/sync_rule_docs.py --check
python -m unittest discover -s .\tests -v
```
