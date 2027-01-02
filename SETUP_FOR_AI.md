# SETUP_FOR_AI.md — AI 自动化安装、验证与回滚手册

本文档面向 AI Agent 或自动化脚本，用于零侵入部署、校验和回滚 `codex-relay-castor` 插件及只读本地拓扑可视化面板。

## 1. 环境前提

- Python **3.11+**（`python --version`）
- Git（`git --version`）
- Codex CLI 与/或 OpenCode CLI（按需）
- **铁律**：安装与校验过程绝不修改 `~/.codex/config.toml`、`~/.codex/auth.json` 或 `~/.gemini/config/config.json`。

## 2. 安装 / 更新插件（零重启热重载）

Windows PowerShell:
```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/install.ps1
```

Linux / macOS:
```bash
bash scripts/install.sh
```

部署目标：
- Windows: `%USERPROFILE%\.gemini\config\plugins\codex-relay-castor`
- Linux / macOS: `~/.gemini/config/plugins/codex-relay-castor`

## 3. 验证门控（全部必须退出码为 0）

```powershell
# 1) 校验云端动态规则 schema、单调不变量与脱敏约束
python scripts/validate_cloud_rules.py rules/cloud_rules.json

# 2) 运行核心单元测试（不要把 test_redact_proxy.py 与 test_cloud_rules.py 放同一 pytest 进程，避免同名 server 模块冲突）
python -m pytest tests/test_cloud_rules.py tests/test_top_p_and_smtp.py tests/test_relay_guards.py tests/test_relay_engine.py tests/test_hot_reload.py tests/test_borrowed_guards.py -v
```

若本仓库包含 `tests/test_redact_proxy.py`，单独执行：
```powershell
python -m pytest tests/test_redact_proxy.py -v
```

## 4. 触发热重载与云端规则同步

在宿主对话中调用：
```json
relay_settings({"sync_cloud_rules": true})
```
核对返回值：
- `hot_reload.last_error` 为 `null`
- `cloud_rules_status.last_error` 为 `null`
- `cloud_rules_status.active_revision` 与最新 `rules/cloud_rules.json` 一致

## 5. 启动本地只读浏览器拓扑可视化（可选，完全独立）

该服务仅监听 `127.0.0.1:8787`，**严格只读**，不会影响运行中的 MCP 服务或任务：

```powershell
python scripts/topology_ui.py --port 8787
```

打开浏览器访问：`http://127.0.0.1:8787`
- 健康检查：`http://127.0.0.1:8787/health` → `{"ok": true, "read_only": true}`
- JSON 状态快照：`http://127.0.0.1:8787/api/state`
- 可通过 `--state-dir` 指定自定义状态目录。

## 6. 常见问题排查

- **GitHub `raw.githubusercontent.com` 仍返回旧 `revision`**：边缘缓存通常需 1~5 分钟刷新，下次 300s 自动轮询或再次调用 `relay_settings(sync_cloud_rules=true)` 会自动拉取。
- **插件修改后旧代理单例未更新**：`top_p_monitor.py` 已内置 `_rebind_existing_proxies()`，热重载时会自动将 `shared_state.PROXY_REGISTRY` 中的单例重绑至新类。
- **Windows 文件锁报错**：优先复用 `castor_platform.atomic_write_json()`（内置 5 次 `PermissionError` 指数退避重试）。

## 7. 回滚

```powershell
git log -n 5 --oneline
git checkout <previous-commit> -- mcp rules scripts
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/install.ps1
```
再调用 `relay_settings({"sync_cloud_rules": true})` 完成零重启回滚。
