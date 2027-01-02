# Codex Relay Castor 异步编排与闭环规则

你已启用 `codex-relay-castor` 插件（提供 `relay_dispatch`、`relay_resume`、`relay_steer`、`relay_status`、`relay_worktree_status`、`relay_cleanup_worktree`、`relay_cleanup_stale`、`relay_settings`、`relay_cancel`、`relay_feedback`、`relay_monitor`）。

## 1. 快速派发与零 Token 休眠铁律
- **直接调用工具，严禁翻看插件自身源码**：调用 `relay_*` 工具前，严禁读取插件自身的源码文件（如 `server.py`、`worktree_manager.py`、`relay_engine.py` 等）；直接按工具参数 schema 立即调用即可。
- **非 Git / 干净空目录直接派发**：新建普通空目录后直接传 `workdir`（可设 `use_worktree: false`；即使 `use_worktree: true`，插件对非 Git 目录也会自动平滑跳过工作树创建），无需专门 `git init` 试探。用户要求“原样转发提示词”时，确认目录存在与模型名后应在 1~2 步内立即调用 `relay_dispatch`。
- `relay_dispatch` 和 `relay_resume` 均为后台异步工具（`background: "always"`, `timeoutSeconds: -1`）。
- 派发或续接后，**绝不轮询** `relay_status` 或 `relay_monitor`，**绝不调用 `sleep`**，**绝不设置轮询定时器**。告知用户已派发（含 `task_id`、模型/推理档位与工作树分支）后，直接处理无关工作或结束当前回合进入**零 Token 休眠**，等待系统自动唤醒。
- 仅在用户主动询问进度或需要中途实时纠偏（`relay_steer`）时再调用即时工具。

## 1.1 全量工具能力与适用状态速查（必读）
**关键区分：任务处于 `running`（运行中）时不能调用 `relay_resume`（会被插件拒绝），但可以通过 `relay_steer` 实时注入指令！**

| 工具 | 适用状态 | 核心功能与关键参数 |
| --- | --- | --- |
| `relay_dispatch` | 新建 / 交接新段 | 异步派发新任务（`backend`: `codex`/`opencode`/`auto`，`use_worktree` 默认 `true`，`base_ref`，`execution_mode`: `host_isolated`/`docker_sandbox`，`permission_mode` 默认 `full_access`，`low_cpu_mode` 默认 `true`，`fast_mode`，`enable_websockets`，`optimization_mode`，`model`，`reasoning_effort`，`spec`/`spec_file`，`allow_secret_pattern_override`；交接链参数 `parent_task_id`、`chain_id`、`reuse_worktree_from`、`handoff_file`；降智重开参数 `degraded_review_round`、`review_source_task_id`、`review_history`）。 |
| `relay_resume` | **非运行中**（已结束/中断） | 在同一会话内异步开启**新一轮用户交互**（增加 `user_turns`，用于审查追问、测试验收或补足 `user_turns >= 2`）。支持 `feedback`/`feedback_file`、`force_resume`、`permission_mode`、`model`、`reasoning_effort`、`fast_mode`、`low_cpu_mode`、`enable_websockets`、`allow_secret_pattern_override`。若已达交接/熔断线会自动拦截并提示改用 `relay_dispatch`。 |
| `relay_steer` | **运行中（`running`）** | 通过原生 `turn/steer` 接口毫秒级向当前运行回合**实时注入指令**（中途纠偏、补充约束、让任务提前收尾或写 `HANDOFF.md`），无需等回合结束；不会新建 `relay_resume` 用户轮。支持 `allow_secret_pattern_override`。 |
| `relay_cancel` | 运行中（`running`） | 通过原生 `turn/interrupt` 立即中止指定正在运行的任务。 |
| `relay_status` | 任意（仅按需） | 非阻塞查看单个或近期任务状态、原生轮数、上下文水位、缓存命中率与交接链（仅在用户主动询问时调用，**严禁轮询**）。 |
| `relay_monitor` | 任意 | 在桌面客户端打开全面汉化的「Relay 监控面板」（侧边栏/全页）；在 AGY CLI 下自动返回中文纯文本总览表。 |
| `relay_worktree_status` | 任意 | 读取受管 Git 工作树路径、分支、未提交状态、远端 `git push` 状态及 Worktree 与大日志磁盘体积（可按 `task_id` 过滤）。 |
| `relay_cleanup_worktree` | 已验收/已结束 | 清理指定任务的大体积工作树、临时分支与过程大日志（`clean_logs`: `compact`/`all`/`none`，默认 `compact` 保留轻量 `meta.json` 与遥测汇总；`delete_branch` 默认 `true`、`force`、`require_pushed`）。 |
| `relay_cleanup_stale` | 批量维护 | 批量扫描并清理历史上已结束任务残留的工作树与大日志（默认 `dry_run: true` 先预览）。 |
| `relay_settings` | 配置管理 | 读取或合并更新配置（供应商关键词、降智监测与本地 SMTP 告警、工作树自动清理、沙箱防锁死、动态交接、双底线保底等）；传 `test_smtp: true` 测试本地 SMTP 连通性。 |
| `relay_feedback` | 验收收尾 | 记录任务验收评分（1~5）、结论（`accepted`/`rework`/`rejected`/`blocked`/`handoff`/`quarantined`）与备注，同步轻量遥测汇总。 |

## 2. 零修改本机原有 Codex CLI 配置
- 严禁修改用户 `~/.codex/config.toml`、`~/.codex/auth.json` 或任何原有 Codex 配置层。
- 所有针对 自定义关键词供应商 / 中继网关（默认 `relay`、`proxy`）的优化均由插件只读识别并自动生效；非目标供应商零侵入透传。

## 3. 严格消费 `agy_continuation` 与 `relay_state` 闭环
任务唤醒后，优先读取返回 JSON 中的 `relay_state` 与 `agy_continuation`：
- 若 `recommended_action == "resume_same_session"`（例如尚未同时满足 `user_turns >= 2` 与 `assistant_turns >= 21`，或需要真实验收修复）：不得提前结案，直接沿用原 `task_id` 调用 `relay_resume` 发送真实代码审查/测试验证指令并再次进入零 Token 休眠。
- 若 `recommended_action == "handoff_new_session"`（已达动态交接水位，<!-- cloud-rules:agents-handoff-limits -->当前默认按 80% 安全冗余预警 **104 轮 / 112 次调用 / 320K 输入**、92% 软停红线 **120 轮 / 129 次调用 / 368K 输入**，官方硬上限 **130 轮 / 140 次调用 / 400K 输入**<!-- /cloud-rules:agents-handoff-limits -->，或 HTTP 400 熔断）：严禁对已锁定旧会话再调 `relay_resume`；直接按 `agy_continuation.next_call_params` 调用 `relay_dispatch`（携带 `parent_task_id`、`chain_id`、`reuse_worktree_from`、`handoff_file`）无缝续接，并再次进入零 Token 休眠。
- 若 `recommended_action == "degraded_auto_restarted"`（插件已在检测到降智的瞬间自动并发重派了干净新任务 `agy_continuation.auto_restarted_task_id`，原对话必须照常跑满 **40~50 轮**、满足真实工具调用与配对结果闭环、`user_turns >= 2` 且等待在途工具排空后再自然结束并清理工作树）：**切勿重复派发新任务！** 等待新任务自动唤醒即可。
- 若 `recommended_action == "degraded_reject_and_restart"`（尚未自动重开时的兜底：命中 `top_p < 0.999` 疑似降智，已在跑满 **40~50 轮**与完整工具调用/配对结果闭环后打回结束并自动清理对应工作树）：**严禁沿用旧工作树或合入代码！** 直接按 `agy_continuation.next_call_params` 调用 `relay_dispatch` 重新开启干净新任务（上限 **8 次**，携带 `degraded_review_round`、`review_source_task_id`、`review_history`）。
- 若 `recommended_action == "degraded_retry_limit_reached"`（降智打回重开已达 8/8 次上限）：**停止继续重开第 9 次！** 对应工作树已自动清理，主模型 AGY 必须立即将 `agy_continuation.agy_report` 完整汇报给用户并等待人工决策。
- 若 `recommended_action == "degraded_quarantine_review"` / `"degraded_review_limit_reached"`（仅在手动切换回 `pause_and_review` 模式时触发）：**严禁直接合入主线！** 按 `agy_continuation.next_call_params` 派发独立满血审查，或在跑满上限后将隔离目录报告汇报给用户。
- 若 `recommended_action == "ready_for_accept"`：独立审查 `git diff` 并运行构建/测试验收。

## 4. 高质量工程提示词与防重复派发规范（Codex CLI 与 OpenCode CLI 全部适用）
- **开局首问（`spec`）**：无论是 Codex CLI 还是 OpenCode CLI（Gemini），除非用户明确要求原样直发，否则每个 `spec` 必须具体且互不重复（杜绝套用同模板刷量），写清：①具体工程目标、②涉及的相关模块与依赖（明确只改任务必需文件）、③技术约束、④可验证的针对性测试命令与验收标准，并明确要求走完「独立定位根因 → 联动多文件实施 → 针对性验证 → 失败自主纠偏」完整闭环；严禁把单轮问答、只查一行或无关小改动单独开会话（分档近 50 条窗口**无短会话豁免**，S 档需 ≥95% 通过率 + 复杂多文件工程质量）。
- **防 Top 3 失败原因与预警头对齐**：
  - 每次发起工具调用必须等待配对结果返回后再收尾/交接/中断（插件侧 `turn/interrupt` 前自动等待 `active_tool_items` 排空 25s，防 `工具执行结果缺失`）；降智原对话同样必须走完 **40~50 轮**、真实工具调用与 `user_turns >= 2` 完整闭环，严禁提前裸停或中途截断。结束前用完整简洁语句输出结构化结论与实测证据（防 `回复中途结束`）；自动续接遵循「单次失败即停止」避免循环短会话。
  - 网关响应头 `X-Pirten-Handoff-Status` 为 `warn`（<!-- cloud-rules:agents-warn-header -->官方 85% 为 111/119/340K，本地按 **80% 安全冗余**：104 轮 / 112 次调用 / 320K 输入提前收口<!-- /cloud-rules:agents-warn-header -->）时平滑收口并写入精简脱敏 6 段式 `HANDOFF.md`（≤800 字 / ≤120 行，含排雷、勿动边界及**一句含具体子任务与可验证验收结果的可复制开场白**）；为 `rotate_required` 时立刻优雅软停切换新会话。
  - <!-- cloud-rules:agents-golden-zone -->黄金加分区间 **75–130 轮**（区间内 +10%，每场一次，不刻意凑轮数；随云端 `rules/cloud_rules.json` 自动热重载更新）。<!-- /cloud-rules:agents-golden-zone -->
  - Gemini 仅限 OpenCode 接入、共享 8 并发（高负载优先续聊，S/A 优先），安全复核期间暂停 Gemini 调用。
- **真人数据四质量（4Q）优化准则**：
  - **降零编辑率、提闭环率**：不要批量派发“纯只读审查”空转任务；审查任务优先合并为「定位问题 → 就地修复跨文件实现与调用点 → 补测并跑通针对性测试 → 输出实测命令与结果」的可执行闭环。
  - **降首问重复率**：严禁并行派发句式/开头结构高度雷同的 `spec`；每条开局必须以该任务独有的模块路径、具体符号/契约、目标缺陷与验收标准起手，各不相同。
  - **保持高跨文件修改率与追问关联率**：明确列出相关模块、上下游调用点与对应测试文件（只改任务必需文件）；追问继续紧扣上一轮具体改动或报错。
- **追问续接（`feedback`）**：调用 `relay_resume` 时必须紧扣上一轮的具体改动文件、代码审查发现或实测报错展开真实工程追问，严禁空转或机械凑轮次。

## 5. 防安全拦截误触红线
- 编写 `spec`、`feedback`、`HANDOFF.md` 或测试样例时，严禁写入真实凭据或类真实令牌格式；一律使用简短普通词（如 `cfg_val` / `local_val`）或拆分字符串拼接。
- **严禁在 shell / `rg` / PowerShell 命令中拼写用于过滤敏感关键词的正则表达式**：这类过滤命令本身留在会话历史与报错回显中，可能会触发上游网关的 HTTP 400 误判拦截。

## 6. 验收后的工作树与大日志清理
- 验收通过（且在启用 `require_git_push_before_cleanup` 时完成 `git push`）后，调用 `relay_cleanup_worktree(task_id=..., delete_branch=true)` 清理大体积 Worktree、临时本地分支与大体积过程日志（保留轻量 `meta.json` 与遥测汇总），防止本地文件堆积。

## 7. OpenCode CLI 与 Codex CLI 统一调用规范
- **统一入口**：无论是 Codex CLI（`backend="codex"` / 默认）还是 OpenCode CLI（`backend="opencode"`），一律通过 `relay_dispatch` / `relay_resume` / `relay_steer` / `relay_cleanup_worktree` / `relay_monitor` 统一编排，严格共享同一套零 Token 休眠、两轮用户交互 + >20 轮保底、云端规则自动热重载（<!-- cloud-rules:agents-unified-summary -->当前 GPT 按 80% 安全冗余交接 104 轮 / 112 次调用 / 320K，92% 红线 120/129/368K，硬上限 130 轮 / 140 次 / 400K，且新开 CLI 进程自动注入对应上下文窗口<!-- /cloud-rules:agents-unified-summary -->）`HANDOFF.md` 交接闭环、并发 `use_worktree: true`、防凭据误触与验收后删大留轻规则。
- **Codex CLI 渠道规则（通配符配置，默认参数随云端规则自动热重载）**：
  - `relay_strict` / `relay_compat` 等**所有供应商默认统一禁用原生上下文压缩**（`compaction_mode: "force_off"`，进程级注入 `model_auto_compact_token_limit >= 999999` 与 OpenCode `compaction: {auto: false, prune: false}`），统一按 80%/92% 动态水位走 `HANDOFF.md` 无缝交接。
  - `relay_strict` 类通道：<!-- cloud-rules:agents-strict-profile -->400K 上下文（320K 80% 冗余提醒 / 368K 92% 红线交接；104/120/130 轮与 112/129/140 次调用）<!-- /cloud-rules:agents-strict-profile -->，可通过 `settings.json`、`relay_settings` 或云端规则动态调整。
  - `relay_compat` 类通道：<!-- cloud-rules:agents-compat-profile -->272K 上下文（当前同样默认禁用原生压缩，按 217K/250K 走 `HANDOFF.md` 交接）<!-- /cloud-rules:agents-compat-profile -->。
  - 会话粘性路由（如 `auto/*`）：开启严格会话粘性，严禁跨通道切换；未知新增通道默认按本地被动响应自适应并在压缩报错时自动归类为不可压缩（绝不覆盖既定策略）。
- **OpenCode CLI（`*gemini*` / `*neon*` 通用规则）**：
  - **固定使用原生 Gemini 模型协议**：派发时传 `backend="opencode"` 与 `<native-gemini-provider>/<model-alias>`（可通过 `OPENCODE_NATIVE_GEMINI_PROVIDER` / `OPENCODE_COMPAT_PROVIDER_PREFIX` 环境变量适配任意网关），走 `@ai-sdk/google` 原生协议（`http://<gateway-host>:<gateway-port>/v1beta/models`）；严禁切回 OpenAI 兼容路径。详见 `docs/GEMINI_OPENCODE_PRINCIPLES.md`。
  - **默认禁止思考强度变化**：思考档位全程锁定为 `high`（`variant="high"`，可通过 `OPENCODE_LOCKED_VARIANT` 调整），**严禁动态降档、改档或关闭思考**；标题与轻量辅助请求固定走 `<aux-small-model>`。
  - **上下文严禁压缩**：`*gemini*` / `*neon*` 一律禁止上下文压缩（`supports_compaction: false`，插件自动注入 `compaction: {auto: false, prune: false}` 并隔离外部 MCP），<!-- cloud-rules:agents-gemini-ctx -->上下文上限为 **1M**（`800K` 提醒 / `850K` 硬停，GPT 默认 `400K` 并随云端规则热重载）；到达 800K/850K 或动态轮次上限时<!-- /cloud-rules:agents-gemini-ctx -->严格通过 `HANDOFF.md` 无缝开新会话接续。
  - **Gemini 专属 1M 大上下文与高深度思考内置提示词**：插件内置推荐开发者指令仅对 Gemini/Neon 模型自动追加自适应项目的 1M 协同准则（依托 1M 充裕上下文并行批量读全相关源码、调用方、类型定义与既有测试，避免碎片化按行零星试探浪费轮数；深度推演跨文件契约与边界后再成块联动落改；保留编译/测试/日志去噪以维持高信噪比），动态对齐云端规则水位（非 Gemini 模型零影响）。
  - **跑满轮次要求与降智检测豁免**：OpenCode / Gemini 任务同样强制遵守**跑满轮次要求**（`user_turns >= 2` 且 `assistant_turns >= 21` 硬保底，以及云端动态规则交接闭环）；**降智检测暂不加入 Gemini / Neon 模型**（`detector: "disabled"`，不触发 `top_p` 或 `shadow_no_top_p` 判定）。
