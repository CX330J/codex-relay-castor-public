# Gemini 原生协议与 OpenCode CLI 调用原理（脱敏版）

本文档说明 `codex-relay-castor` 中 **OpenCode CLI + Gemini 原生协议** 的最新调用原理、路由规范、上下文管理、热重载机制与安全边界。所有网关地址、端口与供应商别名均已脱敏为占位符。

## 1. 总体调用链路

```text
Antigravity / MCP 客户端
  └─ mcp/mcp_bootstrap.py（常驻薄壳 + 拓扑序热重载）
       └─ mcp/server.py（统一编排入口 relay_dispatch / relay_resume / relay_steer）
            └─ mcp/opencode_runtime.py（OpenCodeAppServerClient）
                 └─ 本机 OpenCode CLI（`opencode serve` 本地 HTTP/SSE 事件流）
                      └─ 本地脱敏前置代理（http://127.0.0.1:<gemini-redact-port>/v1beta）
                           └─ 上游网关原生 Gemini 接口（http://<gateway-host>:<gateway-port>/v1beta/models）
                                └─ @ai-sdk/google 原生协议驱动 Gemini 模型
```

### 关键设计原则
1. **强制原生 Gemini 协议，禁用 OpenAI 兼容转发**：
   - 使用 `@ai-sdk/google` 原生 `/v1beta/models` 路径（如 `<native-gemini-provider>/<model-alias>`，匹配 `*gemini*` / `*neon*`）。
   - `normalize_opencode_model()` 支持通过环境变量 `OPENCODE_NATIVE_GEMINI_PROVIDER` 与 `OPENCODE_COMPAT_PROVIDER_PREFIX` 按需将旧的 OpenAI 兼容写法（`<compat-prefix>/<model>`）或裸前缀归一化为原生 Gemini 路由，避免 OpenAI → Gemini 工具 Schema 转换引发 HTTP 400；未配置环境变量时原样透传任意 `<provider>/<model>`。
2. **思考强度全程锁定（禁止动态降档）**：
   - 默认启用 `lock_thinking_variant=True`，所有请求固定携带 `variant="high"`。
   - 严禁在会话中途降档、切换或关闭思考（部分上游网关会直接返回 HTTP 400）。
   - 会话标题等轻量辅助请求通过 `small_model` 路由到轻量模型，避免消耗主模型额度或触发无工具调用限制。
3. **严禁上下文自动压缩（`supports_compaction: false`）**：
   - `telemetry.py` 中对 Gemini / Neon 相关配置统一设置为 `supports_compaction: false`，<!-- cloud-rules:gemini-doc-profile -->`context_window: 1000000`（1M），`steer_context_tokens: 800000`，`hard_interrupt_context_tokens: 850000`<!-- /cloud-rules:gemini-doc-profile -->。
   - 启动 OpenCode 子进程时，通过 `OPENCODE_CONFIG_CONTENT` 进程级注入：
     - `compaction: {"auto": false, "prune": false}`（禁止无工具总结/裁剪压缩）；
     - 隔离外部无关 MCP，减少无关工具 Schema 对上下文窗口的占用。
   - `relay_engine.classify_error()` 会将上游返回的“不支持纯聊天 / 无工具调用 / 仅支持带工具调用”归类为 `http_400_context_overflow`，避免误判为 429 限流或触发无效重试。
4. **双底线、`X-Pirten-Handoff-Status` 预警头与 `HANDOFF.md` 交接闭环**：
   - OpenCode / Gemini 与 Codex 共享同一套编排约束：**用户交互 ≥ 2 轮** 且 **助手轮数 ≥ 21 轮** 硬保底（分档近 50 条去重窗口无短会话豁免，S 档需 ≥95% 且体现复杂多文件工程闭环）。
   - <!-- cloud-rules:gemini-doc-handoff -->到达 800K/850K 上下文水位、动态交接轮次/调用水位（当前 GPT 按 80% 安全冗余预警 104 轮 / 112 次调用 / 320K，92% 红线 120/129/368K，硬上限 130 轮 / 140 次 / 400K，黄金加分区间 75–130 轮，随 `rules/cloud_rules.json` 自动热重载）<!-- /cloud-rules:gemini-doc-handoff -->或旁路代理被动捕获 `X-Pirten-Handoff-Status: warn / rotate_required` 时，不执行 `/compact`，先确保工具调用配对完整并完整收尾，再写入精简脱敏 6 段式 `HANDOFF.md`（含可复制验收开场白）原地复用 Worktree 接续。
   - Gemini 通道仅支持 OpenCode（共享 8 并发，繁忙优先续聊、S/A 优先，安全复核期间暂停 Gemini 调用）。
5. **Gemini 专属 1M 大上下文与高深度思考提示词（非 Gemini 模型零影响）**：
   - `relay_engine.build_relay_developer_instructions()` 仅在 `is_gemini_model(model_name, backend)` 为真时追加自适应技术栈准则：
     - 依托 1M 上下文一次并行批量读全相关源码、调用方、类型定义与既有测试，避免碎片化按行试探浪费轮数；
     - 深度推演跨文件契约、边界/并发异常与回归风险后再成块联动落改；
     - 按项目技术栈裁剪编译/测试/日志回显（如 Python/pytest 用 `-q --tb=short`，Go/Cargo/CMake/ArkTS 仅留报错摘要与尾部关键行），保持高信噪比。
   - `build_min_turn_followup_prompt()` 与 `build_handoff_opening_prompt()` 在续接与交接时同样自动附带该准则。
6. **降智检测豁免**：
   - Gemini / Neon 模型在 `telemetry.py` 中配置为 `detector: "disabled"`、`enforce: false`。
   - `evaluate_provider_degradation()` 遇到 `detector in ("disabled", "none", "off")` 时直接短路返回，不会落入 `top_p` 或 `shadow_no_top_p` 判定。

## 2. 进程隔离与 Windows 稳定性加固

- **MCP 全插件拓扑序热重载（`mcp/mcp_bootstrap.py`）**：
  - 常驻薄壳进程仅持有不可丢弃状态（`sys.modules["_relay_shared_state"]`：stdout 写锁、活跃任务表、后台线程列表、启动闸门、代理注册表、UI 能力标记）。
  - 每次收到 JSON-RPC 请求前检测 `mcp/*.py` 的 `(st_mtime_ns, st_size)`，先做预编译语法校验，再按拓扑序从最早变更模块重载至 `server`，零中断保持后台任务运行。
  - `scripts/install.ps1` 使用 `Sync-DirAtomic` 逐文件原子替换，避免覆盖运行中的模块导致半写入状态。
- **进程树安全回收**：
  - `codex_runtime.py` 与 `opencode_runtime.py` 在 Windows 下终止超时子进程时，额外执行 `taskkill /T /F /PID <pid>` 并等待/关闭 Job Object。
  - `server.py` 的 `_reap_finished_task_processes()` 在启动与退出时仅清理状态已结束且不在活跃表中的残留 `opencode` / `codex` 进程，不影响任何 `running` 任务。

## 3. 脱敏与安全红线

- 本文档及仓库示例均不记录真实公网/内网 IP、鉴权令牌、授权头或个人邮箱。
- 所有 `spec`、`feedback`、`HANDOFF.md` 与测试样例均禁止写入真实凭据或类真实 Token 格式；本地脱敏代理在前置转发层对请求做二次脱敏处理。
- 严禁在 shell 命令中拼写包含敏感关键词的正则过滤表达式，以免回显进入对话上下文触发上游网关误判。

## 4. 相关文档

- 定制化内置提示词全文清单（含 Gemini 上下文精控 3 套变体、技术栈输出裁剪表、追问与交接提示词）：[CUSTOM_PROMPTS.md](./CUSTOM_PROMPTS.md)
