---
name: relay-orchestrator
description: >-
  使用 relay-castor 独立插件向本机 Codex CLI 与 OpenCode CLI 异步派发与编排工程任务。支持零 Token 休眠唤醒、
  自定义供应商关键词检测（默认 relay / proxy）、两轮用户交互与 >20 轮硬保底、云端动态规则自动拉取与零重启热重载
  （当前默认按 80% 安全冗余预警 104 轮 / 112 次调用 / 320K 输入，92% 红线 120/129/368K，硬上限 130 轮 / 140 次 / 400K，黄金区 75-130 轮），以及验收后删大留轻清理。
---

# Codex & OpenCode Relay Castor 编排 SOP

你（AGY / Gemini）负责架构决策、需求拆分、独立代码验收与用户沟通；本机 Codex CLI / OpenCode CLI 负责在受管隔离工作树中完成代码修改、构建与测试验证。

## 1. 快速派发前准备（禁止翻看插件源码）
1. **直接按工具 schema 调用**：严禁读取插件自身源码（`server.py`、`worktree_manager.py` 等）来确认行为。新建干净空目录时直接 `mkdir` 后传 `workdir` 与 `use_worktree: false`（即使 `use_worktree: true`，非 Git 目录也会自动平滑跳过，无需手动 `git init`）。
2. **原样直发提速 / 高质量工程开局（Codex 与 OpenCode 全部适用）**：当用户明确给出提示词并要求“不要修改提示词、直接发送”时，只需确认目录与模型名，在 **1~2 步内立刻调用 `relay_dispatch`**；其他所有 Codex / OpenCode 工程任务一律编写自包含、具体且互不重复的 Markdown `spec`，写清具体目标、涉及的相关模块与依赖（只改必需文件）、技术约束、针对性测试命令与验收标准，确保走完「独立定位根因 → 联动多文件实施 → 针对性测试 → 自主纠偏」闭环；每次工具调用须等配对结果返回后再收尾，结束前完整输出结构化结论；`X-Pirten-Handoff-Status: warn/rotate_required` 触发时按 6 段精简 `HANDOFF.md`（含可复制验收开场白）交接；续接追问（`relay_resume`）紧扣具体改动与实测报错，严禁空转凑轮次。
3. **防凭据误触**：严禁在 `spec`、测试样例或交接文本中写入真实密钥或类真实 Token 格式（插件默认 `auto_replace` 也会自动替换为可配置的简短词 `cfg_val`）。
4. **防重复派发**：并行多个任务时，必须保证各自负责独立模块，且全部设置 `use_worktree: true`。

## 2. 异步派发与零 Token 休眠
- 调用 `relay_dispatch`（默认启用 L1 宿主机隔离工作树；若需要物理容器强隔离可传 `execution_mode: "docker_sandbox"`）。
- 调用返回后台任务标识后，**立即停止调用监控/状态工具，绝不轮询、绝不 `sleep`**，简洁告知用户 `task_id`、工作树分支与模型/推理档位，然后结束本回合进入**零 Token 休眠**等待自动唤醒。
- **运行中（`running`）vs 非运行中指令注入**：
  - 任务仍在 `running` 时**不能调 `relay_resume`**（会被插件拒绝），但可随时调用 `relay_steer(task_id=..., message=...)` 通过原生 `turn/steer` 毫秒级注入指令（中途纠偏、补充约束、提前触发收尾或写 `HANDOFF.md`）；需要立即中止则调 `relay_cancel(task_id=...)`。
  - 只有在回合已结束/停下来后，才能调用 `relay_resume` 开启新一轮用户交互（增加 `user_turns`）。

## 2.1 全量工具速查
| 工具 | 适用状态 | 核心用途 |
| --- | --- | --- |
| `relay_dispatch` | 新建 / 交接新段 | 异步派发任务（支持 `backend`: `codex`/`opencode`/`auto`、`execution_mode`、`permission_mode`、`fast_mode`、`low_cpu_mode`、`enable_websockets`、`use_worktree`、交接链与降智重开参数）。 |
| `relay_resume` | 非运行中 | 同一会话异步续接（增加 `user_turns`，支持 `feedback`/`feedback_file`、`force_resume`、`permission_mode` 等；超阈值自动拦截改用 `relay_dispatch`）。 |
| `relay_steer` | 运行中（`running`） | 原生 `turn/steer` 毫秒级注入实时指令，不新建 `relay_resume` 用户轮。 |
| `relay_cancel` | 运行中（`running`） | 原生 `turn/interrupt` 立即中止任务。 |
| `relay_status` | 任意（仅按需） | 非阻塞查看任务状态、轮数、上下文水位、缓存命中率与交接链（**严禁轮询**）。 |
| `relay_monitor` | 任意 | 打开汉化监控面板（桌面端）或返回中文纯文本总览表（CLI）。 |
| `relay_worktree_status` | 任意 | 查看受管 Worktree 路径、分支、未提交变更、`git push` 状态与磁盘体积。 |
| `relay_cleanup_worktree` | 已结束/已验收 | 清理指定任务工作树、临时分支与大日志（默认 `compact` 删大留轻）。 |
| `relay_cleanup_stale` | 批量维护 | 扫描清理历史残留工作树与大日志（默认 `dry_run: true`）。 |
| `relay_settings` | 配置管理 | 读取/更新插件配置（供应商策略、SMTP 告警、清理开关、交接阈值等）；`test_smtp: true` 测试邮件连通性。 |
| `relay_feedback` | 验收收尾 | 记录验收评分（1~5）、结论与备注，同步轻量遥测汇总。 |

## 3. 自动唤醒后的闭环处置
收到后台完成通知后，先看 `relay_state` 与 `agy_continuation`：

1. **`recommended_action == "resume_same_session"`**：
   - 未同时满足 `user_turns >= 2` 且 `assistant_turns >= 21`，或存在未完成/测试失败项。
   - 使用 `relay_resume` 沿用同一 `task_id`，发送具体的代码审查意见、边界测试要求或失败日志定位，随后再次进入零 Token 休眠。
2. **`recommended_action == "handoff_new_session"`**：
   - 原会话已触发动态交接水位或熔断（<!-- cloud-rules:skill-handoff-limits -->当前默认 80% 冗余 104~120 轮 / 112~129 次调用 / 320K~368K 输入，硬上限 130 轮 / 140 次 / 400K<!-- /cloud-rules:skill-handoff-limits -->，`resume_blocked: true`）。
   - 直接按 `agy_continuation.next_call_params` 调用 `relay_dispatch`（复用原 Worktree 并读取脱敏 `HANDOFF.md`），无需手动搬运历史细节，继续零 Token 休眠。
3. **`recommended_action == "degraded_quarantine_review"`**：
   - 旁路监测命中上游 `top_p < 0.999` 疑似降智并已隔离（`merge_blocked: true`）。
   - **严禁直接合入主线！** 优先按 `agy_continuation.second_round_review_call_params` 派发独立二轮审核，或按 `agy_continuation.fresh_verify_call_params` 另开全新会话从同一基线重新校验。
4. **`recommended_action == "ready_for_accept"`**：
   - 独立检查 `git diff` 并亲自验证关键测试/构建。
   - 验收通过后，合并分支；若开启了 `git push` 校验开关，先完成 `git push`，再调用 `relay_cleanup_worktree(task_id=..., delete_branch=true)` 清理大体积工作树与过程日志（保留轻量 `meta.json` 和汇总遥测）。

## 4. OpenCode CLI 与 Codex CLI 统一调用规范
- **统一编排**：Codex CLI（`backend="codex"`）与 OpenCode CLI（`backend="opencode"`）统一通过 `relay_dispatch` / `relay_resume` / `relay_steer` / `relay_cleanup_worktree` / `relay_monitor` 调用，共享零 Token 休眠、两轮交互 + >20 轮保底、云端规则自动拉取与热重载（<!-- cloud-rules:skill-unified-limits -->默认 GPT 按 80% 安全冗余交接 104/112/320K，92% 红线 120/129/368K，130/140/400K 硬上限<!-- /cloud-rules:skill-unified-limits -->）`HANDOFF.md` 交接闭环、并发 `use_worktree: true` 与删大留轻清理规则。
- **Codex 供应商策略（通配符配置）**：当前所有供应商默认统一禁用原生上下文压缩（`compaction_mode: "force_off"`，统一按 80%/92% 动态水位走 `HANDOFF.md` 交接）；<!-- cloud-rules:skill-provider-limits-public -->`relay_strict` 类通道 400K（320K 80% 预警 / 368K 92% 红线）；`relay_compat` 类通道 272K（217K/250K 交接）<!-- /cloud-rules:skill-provider-limits-public -->；`auto/*` 会话粘性路由严格 `stays=strict`。
- **OpenCode（`*gemini*` / `*neon*`）通用方式**：
  - 统一使用 `backend="opencode"` + `<native-gemini-provider>/<model-alias>`（可通过 `OPENCODE_NATIVE_GEMINI_PROVIDER` / `OPENCODE_COMPAT_PROVIDER_PREFIX` 环境变量适配任意网关），经原生 Gemini 协议（`@ai-sdk/google`）转发，禁止切回 OpenAI 兼容路径。详见 `docs/GEMINI_OPENCODE_PRINCIPLES.md`。
  - **默认禁止思考强度变化**：思考强度全程锁定为 `high`（`variant="high"`，可经 `OPENCODE_LOCKED_VARIANT` 配置），禁止降档或关闭；轻量标题/辅助请求走 `<aux-small-model>`。
  - **上下文严禁压缩**：`*gemini*` / `*neon*` 一律禁止上下文压缩（`supports_compaction: false` + 进程级注入 `compaction: {auto: false, prune: false}` 并隔离外部 MCP），<!-- cloud-rules:skill-gemini-ctx -->上下文上限 **1M**（800K/850K，GPT 默认 400K 且随云端规则自动热重载）<!-- /cloud-rules:skill-gemini-ctx -->，到阈值或动态轮次水位时由 `HANDOFF.md` 交接闭环接管。
  - **跑满轮次要求与降智检测豁免**：OpenCode / Gemini 同样严格执行两轮用户交互 + `>= 21` 助手轮次跑满保底与云端动态规则交接闭环；降智检测暂不加入 Gemini / Neon 模型（已配置 `detector: "disabled"`）。

## 5. 桌面端与 CLI 通用提示
- 在 Antigravity 桌面客户端中，可随时调用 `relay_monitor` 打开全面汉化的「Relay 监控面板」查看双进度条、云端规则状态、交接链与配置开关。
- 在 Antigravity CLI 环境中，`relay_monitor` 自动返回中文纯文本总览表，也可在终端运行 `python scripts/watch.py` 实时查看。
