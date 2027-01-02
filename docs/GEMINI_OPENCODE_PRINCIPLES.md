# Gemini 原生协议与 OpenCode CLI 调用原理

本文档说明 `codex-relay-castor-public` 中 **OpenCode CLI + Gemini 原生协议** 的调用原理、路由规范、上下文管理、热重载机制与安全边界。所有网关地址与模型别名均通过配置或环境变量传入。

## 1. 总体调用链路

```text
Antigravity / MCP 客户端
  └─ mcp/mcp_bootstrap.py（常驻薄壳 + 拓扑序热重载）
       └─ mcp/server.py（统一编排入口 relay_dispatch / relay_resume / relay_steer）
            └─ mcp/opencode_runtime.py（OpenCodeAppServerClient）
                 └─ 本机 OpenCode CLI（`opencode serve` 本地 HTTP/SSE 事件流，适配 1.19.6）
                      └─ 目标网关原生 Gemini 接口（http://<gateway-host>:<gateway-port>/v1beta/models）
                           └─ @ai-sdk/google 原生协议驱动 Gemini 模型
```

### 关键设计原则
1. **强制原生 Gemini 协议，禁用 OpenAI 兼容转发**：
   - 使用 `@ai-sdk/google` 原生 `/v1beta/models` 路径（如 `<native-gemini-provider>/<model-alias>`，匹配 `*gemini*` / `*neon*`）。
   - `normalize_opencode_model()` 支持通过环境变量 `OPENCODE_NATIVE_GEMINI_PROVIDER` 与 `OPENCODE_COMPAT_PROVIDER_PREFIX` 按需将旧的 OpenAI 兼容写法归一化为原生 Gemini 路由；未配置环境变量时原样透传任意 `<provider>/<model>`。
2. **思考强度全程锁定（禁止动态降档）**：
   - 默认启用 `lock_thinking_variant=True`，所有请求固定携带 `variant="high"`（可通过 `OPENCODE_LOCKED_VARIANT` 调整）。
   - 会话标题等轻量辅助请求通过 `small_model` 路由到轻量模型，避免消耗主模型额度或触发无工具调用限制。
3. **默认禁止上下文自动压缩（可动态配置）**：
   - `telemetry.py` 中对 Gemini / Neon 默认设置为 `supports_compaction: false`，`context_window: 1000000`（1M），`steer_context_tokens: 800000`，`hard_interrupt_context_tokens: 850000`。
   - 可通过 `RELAY_OPENCODE_CONTEXT_WINDOW`、`RELAY_OPENCODE_STEER_CONTEXT_TOKENS`、`RELAY_OPENCODE_HARD_INTERRUPT_CONTEXT_TOKENS` 环境变量或 `relay_settings` 动态调整。
   - 启动 OpenCode 子进程时，通过 `OPENCODE_CONFIG_CONTENT` 进程级注入：
     - `compaction: {"auto": false, "prune": false}`；
     - 隔离外部无关 MCP，减少无关工具 Schema 对上下文窗口的占用。
4. **双底线、`X-Pirten-Handoff-Status` 预警头与 `HANDOFF.md` 交接闭环**：
   - OpenCode / Gemini 与 Codex 共享同一套编排约束：默认 **用户交互 ≥ 2 轮** 且 **助手轮数 ≥ 21 轮**（均可动态调整，分档近 50 条去重窗口无短会话豁免，S 档需 ≥95% 且体现复杂多文件工程闭环）。
   - 到达软提醒/硬停水位、104~120 轮（130 轮 / 140 次调用上限，黄金加分区间 75–130 轮）或旁路代理被动捕获 `X-Pirten-Handoff-Status: warn / rotate_required` 时，先确保工具调用配对完整并完整收尾，再写入精简脱敏 6 段式 `HANDOFF.md`（含可复制验收开场白）原地复用 Worktree 接续。
   - Gemini 通道仅支持 OpenCode（共享 8 并发，繁忙优先续聊、S/A 优先，安全复核期间暂停 Gemini 调用）。
5. **Gemini 专属 1M 大上下文与高深度思考提示词（非 Gemini 模型零影响）**：
   - `relay_engine.build_relay_developer_instructions()` 仅在 `is_gemini_model(model_name, backend)` 为真时追加自适应技术栈准则：
     - 依托 1M 上下文一次并行批量读全相关源码、调用方、类型定义与既有测试，避免碎片化按行试探浪费轮数；
     - 深度推演跨文件契约、边界/并发异常与回归风险后再成块联动落改；
     - 按项目技术栈裁剪构建/测试/日志回显，保持高信噪比。
6. **质量监测开关**：
   - Gemini / Neon 模型在 `telemetry.py` 中默认配置为 `detector: "disabled"`、`enforce: false`。

## 2. 进程隔离与 Windows 稳定性加固

- **MCP 全插件拓扑序热重载（`mcp/mcp_bootstrap.py`）**：每次收到 JSON-RPC 请求前检测 `mcp/*.py` 的变更，先做预编译语法校验再按拓扑序重载。
- **进程树安全回收**：Windows 下终止超时子进程时额外执行 `taskkill /T /F /PID <pid>` 并等待/关闭 Job Object。

## 3. 相关文档

- 推荐内置提示词全文清单：[CUSTOM_PROMPTS.md](./CUSTOM_PROMPTS.md)
