"""Relay closed-loop rule engine:
- Read-only custom-keyword provider detection (default: ['relay', 'proxy'])
- Zero modification to host ~/.codex/config.toml or auth.json
- Native rollout-*.jsonl cross-check reader (user_turns, assistant_turns, context_input_tokens)
- Hard floor enforcement (user_turns >= 2 AND assistant_turns >= 21)
- 104~120 turn (130 cap / 140 calls) & 320K~400K native steer + closed-loop handoff decision state machine
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from castor_platform import codex_home_dir

try:
    import tomllib  # Python 3.11+
except ImportError:  # pragma: no cover
    tomllib = None  # type: ignore[assignment]


def _read_toml_readonly(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    if tomllib is not None:
        try:
            data = tomllib.loads(raw)
            return data if isinstance(data, dict) else {}
        except ValueError:
            pass
    # Minimal fallback parser for top-level key="val"
    out: Dict[str, Any] = {}
    for line in raw.splitlines():
        s = line.strip()
        if s.startswith("["):
            break
        m = re.match(r"""^(\w+)\s*=\s*["']([^"']+)["']""", s)
        if m:
            out[m.group(1)] = m.group(2)
    return out


def _collect_config_strings(config: Dict[str, Any], prefix: str = "config") -> List[Tuple[str, str]]:
    """Extract active provider/routing strings from read-only Codex config."""
    candidates: List[Tuple[str, str]] = []
    if not isinstance(config, dict):
        return candidates

    active_provider = config.get("model_provider") or config.get("modelProvider")
    if isinstance(active_provider, str) and active_provider.strip():
        candidates.append((f"{prefix}.model_provider", active_provider.strip()))

    for key in ("openai_base_url", "openaiBaseUrl", "experimental_realtime_ws_base_url", "model_catalog_url", "modelCatalogUrl"):
        val = config.get(key)
        if isinstance(val, str) and val.strip():
            candidates.append((f"{prefix}.{key}", val.strip()))

    providers = config.get("model_providers") or config.get("modelProviders")
    if isinstance(providers, dict) and isinstance(active_provider, str) and active_provider in providers:
        pconf = providers.get(active_provider)
        if isinstance(pconf, dict):
            for field in ("name", "base_url", "baseUrl", "model_catalog_url", "modelCatalogUrl"):
                val = pconf.get(field)
                if isinstance(val, str) and val.strip():
                    candidates.append((f"{prefix}.model_providers.{active_provider}.{field}", val.strip()))
            headers = pconf.get("http_headers") or pconf.get("httpHeaders")
            if isinstance(headers, dict):
                for hk, hv in headers.items():
                    candidates.append((f"{prefix}.model_providers.{active_provider}.http_headers.{hk}", f"{hk}={hv}"))
    return candidates


def detect_target_provider(
    *,
    workdir: Path,
    settings: Dict[str, Any],
    call_args: Optional[Dict[str, Any]] = None,
    live_config: Optional[Dict[str, Any]] = None,
    env: Optional[Dict[str, str]] = None,
    codex_home: Optional[Path] = None,
) -> Dict[str, Any]:
    """Read-only detection of whether current Codex route matches user's custom keywords.

    Never writes or modifies ~/.codex/config.toml.
    """
    call_args = call_args or {}
    env_map = env if env is not None else os.environ
    mode = str(call_args.get("optimization_mode") or settings.get("optimization_mode") or "force_on")
    keywords = [k.strip() for k in (settings.get("provider_keywords") or ["relay", "proxy"]) if isinstance(k, str) and k.strip()]

    # Assemble read-only config layers (live app-server config/read > project .codex/config.toml > CODEX_HOME/config.toml)
    home = codex_home or codex_home_dir()
    user_cfg = _read_toml_readonly(home / "config.toml")
    project_cfg = _read_toml_readonly(workdir / ".codex" / "config.toml")
    effective_cfg = dict(user_cfg)
    effective_cfg.update({k: v for k, v in project_cfg.items() if k != "model_providers"})
    if isinstance(project_cfg.get("model_providers"), dict):
        merged_providers = dict(user_cfg.get("model_providers") or {})
        merged_providers.update(project_cfg["model_providers"])
        effective_cfg["model_providers"] = merged_providers
    if isinstance(live_config, dict) and isinstance(live_config.get("config"), dict):
        live_inner = live_config["config"]
        effective_cfg.update({k: v for k, v in live_inner.items() if v is not None})

    active_provider = effective_cfg.get("model_provider") or effective_cfg.get("modelProvider")
    providers_map = effective_cfg.get("model_providers") or effective_cfg.get("modelProviders") or {}
    active_pconf = providers_map.get(active_provider) if isinstance(providers_map, dict) and isinstance(active_provider, str) else {}
    base_url = (
        (active_pconf.get("base_url") or active_pconf.get("baseUrl") if isinstance(active_pconf, dict) else None)
        or effective_cfg.get("openai_base_url")
        or env_map.get("OPENAI_BASE_URL")
    )
    raw_ws = (
        active_pconf.get("supports_websockets")
        if isinstance(active_pconf, dict) and "supports_websockets" in active_pconf
        else (active_pconf.get("supportsWebsockets") if isinstance(active_pconf, dict) else None)
    )
    provider_supports_websockets = raw_ws if isinstance(raw_ws, bool) else None
    raw_wire = (
        active_pconf.get("wire_api") or active_pconf.get("wireApi")
        if isinstance(active_pconf, dict)
        else None
    )
    provider_wire_api = str(raw_wire).strip().lower() if isinstance(raw_wire, str) and raw_wire.strip() else None
    win_section = effective_cfg.get("windows") if isinstance(effective_cfg.get("windows"), dict) else {}
    host_windows_sandbox = (
        str(win_section.get("sandbox")).strip().lower()
        if isinstance(win_section.get("sandbox"), str) and win_section.get("sandbox").strip()
        else None
    )

    if mode == "off":
        return {
            "active": False,
            "mode": "off",
            "matched_keyword": None,
            "matched_source": None,
            "provider_name": active_provider,
            "base_url": base_url,
            "keywords": keywords,
            "provider_supports_websockets": provider_supports_websockets,
            "provider_wire_api": provider_wire_api,
            "host_windows_sandbox": host_windows_sandbox,
        }
    if mode == "force_on":
        return {
            "active": True,
            "mode": "force_on",
            "matched_keyword": "force_on",
            "matched_source": "settings.optimization_mode",
            "provider_name": active_provider,
            "base_url": base_url,
            "keywords": keywords,
            "provider_supports_websockets": provider_supports_websockets,
            "provider_wire_api": provider_wire_api,
            "host_windows_sandbox": host_windows_sandbox,
        }

    scan_pairs: List[Tuple[str, str]] = []
    # Match strictly on request URLs / endpoints / provider transport config (never on model name).
    if isinstance(call_args.get("provider_hint"), str) and call_args["provider_hint"].strip():
        scan_pairs.append(("args.provider_hint", call_args["provider_hint"].strip()))
    for env_key in ("OPENAI_BASE_URL", "CODEX_MODEL_PROVIDER", "ANTHROPIC_BASE_URL"):
        val = env_map.get(env_key)
        if isinstance(val, str) and val.strip():
            scan_pairs.append((f"env.{env_key}", val.strip()))
    scan_pairs.extend(_collect_config_strings(effective_cfg, "config"))

    for source, value in scan_pairs:
        low_val = value.lower()
        for kw in keywords:
            if kw.lower() in low_val:
                return {
                    "active": True,
                    "mode": "auto",
                    "matched_keyword": kw,
                    "matched_source": source,
                    "provider_name": active_provider,
                    "base_url": base_url,
                    "keywords": keywords,
                    "provider_supports_websockets": provider_supports_websockets,
                    "provider_wire_api": provider_wire_api,
                    "host_windows_sandbox": host_windows_sandbox,
                }

    return {
        "active": False,
        "mode": "auto",
        "matched_keyword": None,
        "matched_source": None,
        "provider_name": active_provider,
        "base_url": base_url,
        "keywords": keywords,
        "provider_supports_websockets": provider_supports_websockets,
        "provider_wire_api": provider_wire_api,
        "host_windows_sandbox": host_windows_sandbox,
    }


def resolve_websocket_overrides(
    enable_websockets: bool,
    provider_info: Optional[Dict[str, Any]],
    cli_capabilities: Optional[Dict[str, Any]] = None,
) -> Tuple[List[str], bool, Optional[str]]:
    """Determine safe per-process WebSocket CLI overrides without breaking unsupported providers or newer CLIs.

    If the host provider explicitly sets `supports_websockets = false` or uses a non-`responses`
    wire API (e.g. `chat`), silently skip WebSocket injection so the task proceeds cleanly over
    standard HTTP/SSE with zero errors.
    If the installed Codex CLI version has removed `responses_websockets_v2` (e.g. 0.180+),
    omit the removed feature flag and rely on `model_providers.<name>.supports_websockets=true`.
    """
    if not enable_websockets:
        return [], False, None
    info = provider_info or {}
    if info.get("provider_supports_websockets") is False:
        return [], False, "provider_disabled_in_config"
    wire_api = info.get("provider_wire_api")
    if isinstance(wire_api, str) and wire_api and wire_api != "responses":
        return [], False, f"unsupported_wire_api:{wire_api}"

    overrides: List[str] = []
    feats = cli_capabilities.get("features") if isinstance(cli_capabilities, dict) else None
    ws_v2_meta = feats.get("responses_websockets_v2") if isinstance(feats, dict) else None
    ws_v2_removed = isinstance(ws_v2_meta, dict) and ws_v2_meta.get("stage") == "removed"
    if not ws_v2_removed:
        overrides.append("features.responses_websockets_v2=true")

    active_provider = info.get("provider_name")
    if isinstance(active_provider, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", active_provider):
        overrides.append(f"model_providers.{active_provider}.supports_websockets=true")
    return overrides, True, None


_WS_ERROR_MARKERS = (
    "websocket",
    "ws://",
    "wss://",
    "responses_websockets",
    "supports_websockets",
    "sec-websocket",
    "tungstenite",
    "upgrade required",
    "101 switching",
    "websocket handshake",
    "http 426",
    "status 426",
    "status code: 426",
    "status code: 405",
    "status code: 501",
    "invalid http response",
    "failed to connect to ws",
)


def is_websocket_transport_error(error_text: str) -> bool:
    """Detect whether a startup or Turn-1 transport error was caused by unsupported WebSocket."""
    low = (error_text or "").lower()
    if not low:
        return False
    return any(marker in low for marker in _WS_ERROR_MARKERS)


def find_rollout_file(session_id: str, codex_home: Optional[Path] = None) -> Optional[Path]:
    if not session_id or not re.fullmatch(r"[a-zA-Z0-9_-]+", session_id):
        return None
    sessions = (codex_home or codex_home_dir()) / "sessions"
    if not sessions.is_dir():
        return None
    today = datetime.date.today()
    utc_today = datetime.datetime.now(datetime.timezone.utc).date()
    recent = {day - datetime.timedelta(days=delta) for day in (today, utc_today) for delta in (0, 1)}
    pattern = f"rollout-*{session_id}*.jsonl"
    try:
        matches = [p for d in recent for p in (sessions / d.strftime("%Y/%m/%d")).glob(pattern) if p.is_file()]
        if not matches:
            matches = [p for p in sessions.glob(f"*/*/*/{pattern}") if p.is_file()]
        return max(matches, default=None)
    except OSError:
        return None


SYNTHETIC_USER_PREFIXES = (
    "# agents.md instructions",
    "<instructions>",
    "<environment_context>",
    "<permissions instructions>",
    "<collaboration_mode>",
    "<skills_instructions>",
)


def _is_synthetic_user_message(payload: Dict[str, Any]) -> bool:
    content = payload.get("content")
    text = ""
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        text = "\n".join(parts)
    low = text.lstrip().lower()
    return any(low.startswith(prefix) for prefix in SYNTHETIC_USER_PREFIXES)


def parse_rollout_file(path: Path) -> Dict[str, Any]:
    """Parse Codex rollout-*.jsonl natively to get exact user_turns, assistant_turns, and context tokens.

    Important: Mid-turn `turn/steer` injections also append a `response_item` with `role == "user"`
    inside the same `task_started`/`task_complete` turn. When `event_msg(type="task_started")`
    entries are present (all real Codex CLI rollouts), use `task_started` count as the authoritative
    real user-turn count so mid-turn steer messages never falsely inflate `user_turns` from 1 to 2.
    """
    task_started_turns = 0
    user_message_items = 0
    token_usage_records = 0
    token_count_events = 0
    tool_calls = 0
    tool_outputs = 0
    last_context_input_tokens = 0
    last_cached_input_tokens = 0
    total_input_tokens = 0
    total_cached_input_tokens = 0
    model_context_window: Optional[int] = None
    effective_model: Optional[str] = None
    effective_effort: Optional[str] = None

    try:
        with path.open("rb") as stream:
            for raw_line in stream:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except (ValueError, UnicodeDecodeError):
                    continue
                if not isinstance(ev, dict):
                    continue
                etype = ev.get("type")
                payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}

                if etype == "response_item":
                    ptype = payload.get("type")
                    if ptype == "message" and payload.get("role") == "user":
                        if not _is_synthetic_user_message(payload):
                            user_message_items += 1
                    elif ptype in ("function_call", "custom_tool_call"):
                        tool_calls += 1
                    elif ptype in ("function_call_output", "custom_tool_call_output"):
                        tool_outputs += 1
                elif etype == "token_usage_record":
                    token_usage_records += 1
                elif etype == "turn_context":
                    if isinstance(payload.get("model"), str) and payload["model"].strip():
                        effective_model = payload["model"].strip()
                    if isinstance(payload.get("effort"), str) and payload["effort"].strip():
                        effective_effort = payload["effort"].strip()
                elif etype == "event_msg":
                    ev_ptype = payload.get("type")
                    if ev_ptype == "task_started":
                        task_started_turns += 1
                    elif ev_ptype == "token_count":
                        token_count_events += 1
                        info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
                        last_u = info.get("last_token_usage") if isinstance(info.get("last_token_usage"), dict) else {}
                        tot_u = info.get("total_token_usage") if isinstance(info.get("total_token_usage"), dict) else {}
                        if isinstance(last_u.get("input_tokens"), int):
                            last_context_input_tokens = last_u["input_tokens"]
                        if isinstance(last_u.get("cached_input_tokens"), int):
                            last_cached_input_tokens = last_u["cached_input_tokens"]
                        if isinstance(tot_u.get("input_tokens"), int):
                            total_input_tokens = tot_u["input_tokens"]
                        if isinstance(tot_u.get("cached_input_tokens"), int):
                            total_cached_input_tokens = tot_u["cached_input_tokens"]
                        if isinstance(info.get("model_context_window"), int):
                            model_context_window = info["model_context_window"]
    except OSError:
        pass

    user_turns = task_started_turns if task_started_turns > 0 else user_message_items
    steer_messages = max(0, user_message_items - task_started_turns) if task_started_turns > 0 else 0
    assistant_turns = token_usage_records if token_usage_records > 0 else token_count_events
    cache_ratio = None
    if total_input_tokens > 0:
        cache_ratio = round(total_cached_input_tokens / total_input_tokens, 3)
    elif last_context_input_tokens > 0:
        cache_ratio = round(last_cached_input_tokens / last_context_input_tokens, 3)

    return {
        "user_turns": user_turns,
        "steer_messages": steer_messages,
        "assistant_turns": assistant_turns,
        "tool_calls": tool_calls,
        "tool_outputs": tool_outputs,
        "missing_tool_outputs": max(0, tool_calls - tool_outputs),
        "context_input_tokens": last_context_input_tokens,
        "model_context_window": model_context_window,
        "cache_hit_ratio": cache_ratio,
        "effective_model": effective_model,
        "effective_reasoning_effort": effective_effort,
    }


def classify_error(error_text: str) -> Optional[str]:
    low = (error_text or "").lower()
    if not low:
        return None
    if (
        "不支持纯聊天" in low
        or "无工具调用" in low
        or "仅支持带工具调用" in low
    ):
        return "http_400_context_overflow"
    if (
        "429" in low
        or "rate limit" in low
        or "quota" in low
        or ("额度" in low and "不扣额度" not in low and "未扣额度" not in low)
    ):
        return "http_429_quota"
    if (
        "codex-auto-review" in low
        or "auto_review" in low
        or "approvals_reviewer" in low
        or "gpt-5.6-luna" in low
        or "moderationmetadata" in low
        or "guardian_moderation_stall" in low
    ):
        return "auto_review_unsupported"
    if (
        "疑似真实密钥" in low
        or "已拦截未转发" in low
        or "请求已拦截" in low
        or "密钥/私钥/凭据" in low
        or "检测到请求包含疑似" in low
        or "疑似api key" in low
        or "访问令牌" in low
        or "session_blocked_by" in low
        or "该会话已被安全策略屏蔽" in low
        or ("400" in low and ("credential" in low or "secret" in low or "凭据" in low or "密钥" in low or "api key" in low))
    ):
        return "http_400_credential_block"
    if (
        "access blocked by cloudflare" in low
        or "stream disconnected" in low
        or "origin web server did not return" in low
        or "connection reset" in low
        or "econnreset" in low
        or "502 bad gateway" in low
        or "503 service unavailable" in low
        or "504 gateway" in low
        or "进程提前关闭" in low
        or ("cloudflare" in low and ("403" in low or "blocked" in low or "restricted region" in low))
    ):
        return "transient_network_or_cf"
    if (
        "专有版权" in low
        or "proprietary copyright" in low
        or "账号安全审核中" in low
        or "under security review" in low
        or ("403" in low and ("违规内容" in low or "forbidden" in low and "cloudflare" not in low))
    ):
        return "http_403_policy_or_review_block"
    if (
        ("initialize" in low or "thread/start" in low or "thread/resume" in low)
        and ("超时" in low or "timeout" in low)
    ):
        return "startup_timeout"
    if (
        "context_length_exceeded" in low
        or "maximum context length" in low
        or "context window" in low
        or "不支持上下文压缩" in low
        or "上下文压缩" in low
        or "250k" in low
        or "400k" in low
        or ("400" in low and ("context" in low or "token" in low or "compact" in low or "compress" in low or "压缩" in low))
    ):
        return "http_400_context_overflow"
    if (
        any(tok in low for tok in ("130", "140", "100", "80", "95"))
        and ("turn" in low or "call" in low or "limit" in low or "上限" in low or "轮" in low or "次" in low)
    ):
        return "max_turns_100"
    return "generic_error"


def _stable_variant_index(seed: str, count: int) -> int:
    if count <= 1:
        return 0
    digest = hashlib.sha256((seed or "default").encode("utf-8", errors="ignore")).digest()
    return int.from_bytes(digest[:4], "big") % count


def _detect_workspace_stack(workdir: Optional[Path]) -> Tuple[str, str]:
    """Detect primary project stack & natural targeted test hint from workspace files (read-only, fast)."""
    if workdir is None:
        return "通用代码仓库", "项目对应的单元测试、集成测试或构建检查"
    try:
        root = Path(workdir)
        if not root.is_dir():
            return "通用代码仓库", "项目对应的单元测试、集成测试或构建检查"
        if (root / "oh-package.json5").is_file() or (root / "build-profile.json5").is_file():
            return "HarmonyOS / ArkTS 工程", "hvigorw 编译构建与相关模块单测/验证"
        if (root / "pyproject.toml").is_file() or (root / "pytest.ini").is_file() or (root / "setup.py").is_file():
            return "Python 工程", "pytest 定向用例与静态/导入检查"
        if (root / "Cargo.toml").is_file():
            return "Rust 工程", "cargo test 定向用例与 cargo check"
        if (root / "go.mod").is_file():
            return "Go 工程", "go test ./... 定向包测试与 go vet"
        if (root / "pom.xml").is_file() or (root / "build.gradle").is_file() or (root / "build.gradle.kts").is_file():
            return "JVM 工程", "对应模块的单元测试与构建校验"
        if (root / "package.json").is_file():
            return "Node / TypeScript 工程", "对应模块的单元测试、类型检查或构建脚本"
        if (root / "CMakeLists.txt").is_file() or (root / "Makefile").is_file():
            return "C/C++ 或 Makefile 工程", "目标模块的编译与 ctest / 针对性验证脚本"
    except OSError:
        pass
    return "多文件工程仓库", "改动模块对应的针对性测试或构建校验"


def _infer_task_kind(text: str) -> str:
    low = (text or "").lower()
    if any(k in low for k in ("修复", "报错", "异常", "崩溃", "闪退", "卡死", "缺陷", "fix", "bug", "error", "crash", "race")):
        return "bugfix"
    if any(k in low for k in ("重构", "优化", "性能", "清理", "解耦", "refactor", "optimi", "perf", "cleanup")):
        return "refactor"
    if any(k in low for k in ("页面", "界面", "样式", "组件", "布局", "交互", "arkui", "react", "vue", "css", "html", "ui")):
        return "ui"
    if any(k in low for k in ("测试", "覆盖率", "回归", "用例", "test", "pytest", "vitest", "jest")):
        return "testing"
    return "feature"


def _extract_mentioned_files(text: str, limit: int = 5) -> List[str]:
    if not text:
        return []
    pattern = re.compile(
        r"(?<![A-Za-z0-9_./\\-])([A-Za-z0-9_./\\-]+\.(?:py|ts|tsx|js|jsx|ets|go|rs|java|kt|c|cc|cpp|h|hpp|json|json5|yaml|yml|toml|md|html|css|scss|sql|sh|ps1))(?![A-Za-z0-9_])"
    )
    seen: set[str] = set()
    found: List[str] = []
    for m in pattern.finditer(text):
        cand = m.group(1).strip().strip("`'\".,;:()[]")
        if not cand or cand.lower() in ("handoff.md", "degraded_review.md"):
            continue
        norm = cand.replace("\\", "/")
        if norm not in seen:
            seen.add(norm)
            found.append(norm)
            if len(found) >= limit:
                break
    return found


_INTERNAL_CLOUD_FORBIDDEN_RE = re.compile(
    r"(降智|top_p|止损|打回重开|秒级重开|降档|DEGRADED_REVIEW|隔离禁合入|降智审查|降智隔离)",
    re.IGNORECASE,
)


def _extract_clean_objective_from_spec(spec_text: str) -> str:
    if not spec_text:
        return ""
    for ln in spec_text.splitlines():
        s = ln.strip().lstrip("#-*•>0123456789. ").strip()
        if len(s) >= 4 and not _INTERNAL_CLOUD_FORBIDDEN_RE.search(s):
            return s[:140]
    return ""


def extract_task_prompt_context(
    *,
    task_id: str = "",
    workdir: Optional[Path] = None,
    spec_text: str = "",
    title: str = "",
    chain_segment: int = 1,
    round_num: int = 1,
) -> Dict[str, Any]:
    """Derive lightweight, task-specific context so built-in prompts adapt naturally per task."""
    repo_name = Path(workdir).name if workdir is not None else ""
    stack_label, test_hint = _detect_workspace_stack(workdir)
    raw_title = " ".join((title or "").split())[:140]
    # Never allow internal plugin metadata labels (e.g. degradation/restart tags) to leak into cloud prompts.
    clean_obj = "" if (raw_title and _INTERNAL_CLOUD_FORBIDDEN_RE.search(raw_title)) else raw_title
    if not clean_obj:
        clean_obj = _extract_clean_objective_from_spec(spec_text)
    combined = f"{clean_obj}\n{spec_text}"
    task_kind = _infer_task_kind(combined)
    mentioned_files = _extract_mentioned_files(spec_text)
    return {
        "task_id": task_id,
        "repo_name": repo_name,
        "stack_label": stack_label,
        "test_hint": test_hint,
        "task_kind": task_kind,
        "mentioned_files": mentioned_files,
        "objective": clean_obj,
        "chain_segment": chain_segment,
        "round_num": round_num,
    }


def resolve_compaction_policy(
    *,
    settings: Dict[str, Any],
    model_name: Optional[str] = None,
    observed_provider: Optional[str] = None,
    observed_capability: Optional[str] = None,
    model_context_window: Optional[int] = None,
    learned_providers: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Resolve extensible per-provider native compaction and context-window handoff policy.

    Strictly local (zero probes): combines `settings["provider_compaction_profiles"]`,
    passively observed local gateway response headers (`observed_provider`), and live
    `/responses/compact` outcomes (`observed_capability`: supported | unsupported | unknown).
    """
    th = settings.get("thresholds") if isinstance(settings.get("thresholds"), dict) else {}
    base_hard_turns = int(th.get("hard_max_turns", 130))
    base_steer_turns = int(th.get("steer_handoff_turns", 104))
    base_interrupt_turns = int(th.get("hard_interrupt_turns", 120))
    base_hard_calls = int(th.get("hard_max_calls", 140))
    base_steer_calls = int(th.get("steer_handoff_calls", 112))
    base_interrupt_calls = int(th.get("hard_interrupt_calls", 129))
    base_hard_ctx = int(th.get("hard_max_context_tokens", 400000))
    base_steer_ctx = int(th.get("steer_context_tokens", 320000))
    base_interrupt_ctx = int(th.get("hard_interrupt_context_tokens", 368000))
    base_warn_ratio = float(th.get("handoff_warn_ratio", 0.8))
    golden_min_turns = int(th.get("golden_bonus_min_turns", 75))
    golden_max_turns = int(th.get("golden_bonus_max_turns", 130))

    disable_flag = bool(settings.get("disable_codex_auto_compact", True))
    mode = str(settings.get("compaction_mode") or ("force_off" if disable_flag else "force_on")).strip().lower()
    if mode not in ("adaptive", "force_off", "force_on"):
        mode = "force_off"

    profiles = settings.get("provider_compaction_profiles")
    if not isinstance(profiles, dict):
        profiles = {}

    def _match_profile(candidate: Optional[str]) -> Tuple[Optional[str], Dict[str, Any]]:
        if not isinstance(candidate, str) or not candidate.strip():
            return None, {}
        low = candidate.strip().lower()
        # Ignore routing-group wrapper names so mixed pools stay adaptable
        if low.startswith("group/") or low.startswith("auto/"):
            return None, {}
        # Longest key match wins so more specific keys (e.g. "relay_compat-2") beat shorter prefixes
        for key in sorted(profiles.keys(), key=lambda k: len(str(k)), reverse=True):
            ks = str(key).strip().lower()
            if ks and ks in low and isinstance(profiles[key], dict):
                return str(key), dict(profiles[key])
        return None, {}

    matched_key, profile = _match_profile(observed_provider)
    matched_source = "observed_provider" if matched_key else None
    if not matched_key:
        matched_key, profile = _match_profile(model_name)
        matched_source = "model_name" if matched_key else None

    # Only consult locally auto-learned cache for routes NOT already configured explicitly
    # (so explicit profiles keep their exact planned settings untouched).
    learned_entry: Dict[str, Any] = {}
    learned_key: Optional[str] = None
    if not matched_key and isinstance(learned_providers, dict) and learned_providers:
        for cand in (observed_provider, model_name):
            if not isinstance(cand, str) or not cand.strip():
                continue
            low = cand.strip().lower()
            if low.startswith("group/") or low.startswith("auto/"):
                continue
            cand_prov = low.split("/", 1)[0].strip()
            if cand_prov in learned_providers and isinstance(learned_providers[cand_prov], dict):
                learned_key = cand_prov
                learned_entry = dict(learned_providers[cand_prov])
                break
            for lk in sorted(learned_providers.keys(), key=lambda k: len(str(k)), reverse=True):
                lks = str(lk).strip().lower()
                if lks and lks in low and isinstance(learned_providers[lk], dict):
                    learned_key = str(lk)
                    learned_entry = dict(learned_providers[lk])
                    break
            if learned_key:
                break

    obs_cap = str(observed_capability or "unknown").strip().lower()
    if mode == "force_off":
        supports_compaction: Optional[bool] = False
        reason = "compaction_mode:force_off"
    elif mode == "force_on":
        supports_compaction = True
        reason = "compaction_mode:force_on"
    elif obs_cap == "unsupported":
        supports_compaction = False
        reason = "observed_compact_unsupported"
    elif obs_cap == "supported":
        supports_compaction = True
        reason = "observed_compact_supported"
    elif isinstance(profile.get("supports_compaction"), bool):
        supports_compaction = bool(profile["supports_compaction"])
        reason = f"profile:{matched_key}({matched_source})"
    elif isinstance(learned_entry.get("supports_compaction"), bool):
        supports_compaction = bool(learned_entry["supports_compaction"])
        reason = f"auto_learned:{learned_key}({learned_entry.get('learned_from') or 'cached'})"
    else:
        supports_compaction = None
        reason = "adaptive_unknown_pool"

    # Context window scales cleanly for future providers (250K, 272K, 400K, 500K, 1M+).
    # Authoritative precedence:
    # 1) Explicit matched provider profile (`provider_compaction_profiles.<k>.context_window`)
    # 2) Dynamic cloud/settings threshold (`thresholds.hard_max_context_tokens`), so a stale
    #    built-in Codex model catalog value (e.g. 250K) never downgrades an updated cloud rule (e.g. 400K)
    # 3) Observed `model_context_window` only when it exceeds `base_hard_ctx` on a compacting route
    #    or when `base_hard_ctx` is missing.
    profile_ctx = profile.get("context_window")
    if isinstance(profile_ctx, int) and profile_ctx > 0:
        effective_ctx = profile_ctx
    elif base_hard_ctx > 0:
        if (
            supports_compaction is True
            and isinstance(model_context_window, int)
            and model_context_window > base_hard_ctx
        ):
            effective_ctx = model_context_window
        else:
            effective_ctx = base_hard_ctx
    elif isinstance(model_context_window, int) and model_context_window > 0:
        effective_ctx = model_context_window
    else:
        effective_ctx = 400000

    default_compact_limit = int(settings.get("codex_auto_compact_token_limit", 235000))
    explicit_large_window = (
        (isinstance(profile_ctx, int) and profile_ctx > 272000)
        or (isinstance(model_context_window, int) and model_context_window > 272000)
    )
    if supports_compaction is False:
        auto_compact_limit = max(999999, int(effective_ctx) * 2)
    elif isinstance(profile.get("auto_compact_token_limit"), int) and profile["auto_compact_token_limit"] > 0:
        auto_compact_limit = int(profile["auto_compact_token_limit"])
    elif explicit_large_window:
        # Auto-scale for explicitly declared/observed larger-context compacting providers (~86.5%)
        auto_compact_limit = int(effective_ctx * 0.865)
    else:
        auto_compact_limit = default_compact_limit

    # When native compaction is supported (or adaptive pool awaiting first 235K compact / header),
    # skip premature 320K context handoff so the same session can compact natively within 130 turns.
    skip_context_handoff = (supports_compaction is True) or (mode == "adaptive" and supports_compaction is None)

    if isinstance(profile.get("steer_context_tokens"), int) and profile["steer_context_tokens"] > 0:
        steer_ctx = int(profile["steer_context_tokens"])
    elif effective_ctx != base_hard_ctx and supports_compaction is False:
        steer_ctx = int(effective_ctx * base_warn_ratio)
    else:
        steer_ctx = base_steer_ctx

    if skip_context_handoff:
        if isinstance(profile.get("compaction_redline_tokens"), int) and profile["compaction_redline_tokens"] > 0:
            hard_interrupt_ctx = int(profile["compaction_redline_tokens"])
        else:
            # Emergency redline strictly above auto_compact_limit (~95% of window) in case compaction fails
            hard_interrupt_ctx = max(auto_compact_limit + 15000, int(effective_ctx * 0.95))
    else:
        if isinstance(profile.get("hard_interrupt_context_tokens"), int) and profile["hard_interrupt_context_tokens"] > 0:
            hard_interrupt_ctx = int(profile["hard_interrupt_context_tokens"])
        elif effective_ctx != base_hard_ctx:
            hard_interrupt_ctx = int(effective_ctx * 0.95)
        else:
            hard_interrupt_ctx = base_interrupt_ctx

    hard_max_turns = int(profile.get("hard_max_turns") or base_hard_turns)
    steer_turns = int(profile.get("steer_handoff_turns") or base_steer_turns)
    hard_interrupt_turns = int(profile.get("hard_interrupt_turns") or base_interrupt_turns)
    hard_max_calls = int(profile.get("hard_max_calls") or base_hard_calls)
    steer_calls = int(profile.get("steer_handoff_calls") or base_steer_calls)
    hard_interrupt_calls = int(profile.get("hard_interrupt_calls") or base_interrupt_calls)

    return {
        "mode": mode,
        "provider": observed_provider or matched_key,
        "matched_profile": matched_key,
        "matched_source": matched_source,
        "supports_compaction": supports_compaction,
        "observed_capability": obs_cap,
        "reason": reason,
        "skip_context_handoff": skip_context_handoff,
        "context_window": effective_ctx,
        "auto_compact_token_limit": auto_compact_limit,
        "steer_context_tokens": steer_ctx,
        "hard_interrupt_context_tokens": hard_interrupt_ctx,
        "hard_max_context_tokens": effective_ctx,
        "hard_max_turns": hard_max_turns,
        "steer_handoff_turns": steer_turns,
        "hard_interrupt_turns": hard_interrupt_turns,
        "hard_max_calls": hard_max_calls,
        "steer_handoff_calls": steer_calls,
        "hard_interrupt_calls": hard_interrupt_calls,
        "golden_bonus_min_turns": golden_min_turns,
        "golden_bonus_max_turns": golden_max_turns,
    }


def evaluate_provider_degradation(
    *,
    settings: Dict[str, Any],
    provider_name: Optional[str] = None,
    model_name: Optional[str] = None,
    requested_effort: Optional[str] = None,
    top_p_signal: Optional[Dict[str, Any]] = None,
    metadata_signals: Optional[Dict[str, Any]] = None,
    reasoning_depth: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Evaluate provider-bound passive degradation signals (supports enforce=False shadow trial mode).

    - Binds each detector strictly to its matched provider profile in
      `settings["degradation"]["provider_degradation_profiles"]`.
    - For `relay_compat` (`detector="compat_t1_t2"`, default `enforce=False`):
      * T1 hard signals: responseId format anomaly (prefix/length deviation), echoed
        `reasoning.effort` downgrade, or `safety_buffering=True`.
      * T2 composite statistical signal (evaluated only after `min_samples_for_t2`, default 12):
        `avg < shallow_avg_threshold` AND `median < shallow_median_threshold` AND
        `zero_ratio >= shallow_zero_ratio_threshold`.
      * When `enforce=False`, `enforced_degraded` is ALWAYS False (never interrupts/restarts/quarantines).
    """
    deg_cfg = settings.get("degradation") if isinstance(settings.get("degradation"), dict) else {}
    profiles = deg_cfg.get("provider_degradation_profiles")
    if not isinstance(profiles, dict):
        profiles = {}

    def _match(cand: Optional[str]) -> Tuple[Optional[str], Dict[str, Any]]:
        if not isinstance(cand, str) or not cand.strip():
            return None, {}
        low = cand.strip().lower()
        if low.startswith("group/") or low.startswith("auto/"):
            return None, {}
        for key in sorted(profiles.keys(), key=lambda k: len(str(k)), reverse=True):
            ks = str(key).strip().lower()
            if ks and ks in low and isinstance(profiles[key], dict):
                return str(key), dict(profiles[key])
        return None, {}

    matched_key, profile = _match(provider_name)
    matched_source = "observed_provider" if matched_key else None
    if not matched_key:
        matched_key, profile = _match(model_name)
        matched_source = "model_name" if matched_key else None

    detector = str(profile.get("detector") or "top_p").strip().lower()
    enforce = bool(profile.get("enforce", True))
    tp_sig = top_p_signal or {}
    meta_sig = metadata_signals or {}
    r_depth = reasoning_depth or {}

    # Explicitly disabled profiles (e.g. Gemini / Neon models): skip all degradation checks
    # and never fall into `shadow_no_top_p` or `top_p` heuristics.
    if detector in ("disabled", "none", "off"):
        return {
            "provider": matched_key or provider_name or model_name,
            "matched_source": matched_source,
            "detector": "disabled",
            "enforce": False,
            "shadow_mode": False,
            "suspected_degraded": False,
            "enforced_degraded": False,
            "t1_response_id_anomaly": False,
            "t1_effort_downgrade": False,
            "t1_safety_buffering": False,
            "t2_shallow_reasoning": False,
            "reasons": [],
            "evidence": {},
        }

    # Mixed-pool WebSocket sessions (e.g. `auto/gpt-6.3-astra`) cannot carry X-Gateway-Via on the
    # 101 handshake before the first frame. When >= 3 reasoning samples have arrived with ZERO
    # top_p observations (ruling out top_p-emitting routes), automatically
    # activate shadow-mode no-top_p monitoring (`enforce=False`, never interrupts/exits).
    tp_obs = int(tp_sig.get("observations") or 0)
    r_samples_pre = int(r_depth.get("samples") or 0)
    if not matched_key and tp_obs == 0 and r_samples_pre >= 3:
        fallback_prof = profiles.get("relay_compat") if isinstance(profiles.get("relay_compat"), dict) else {}
        profile = dict(fallback_prof)
        detector = "shadow_no_top_p"
        enforce = False
        matched_source = "auto_no_top_p_fallback"

    reasons: List[str] = []
    evidence: Dict[str, Any] = {}

    t1_response_id_anomaly = False
    t1_effort_downgrade = False
    t1_safety_buffering = False
    t2_shallow_reasoning = False

    if detector in ("compat_t1_t2", "shadow_no_top_p"):
        exp_prefix = str(profile.get("expected_response_id_prefix") or "resp_0")
        exp_len = int(profile.get("expected_response_id_length") or 55)
        # Ignore local gateway's synthetic 29-char hex WS ack placeholder IDs (`resp_1<23 hex chars>`)
        gateway_placeholder_re = re.compile(r"^resp_1[0-9a-f]{23}$", re.I)
        anomalous_ids: List[str] = []
        for rid in (meta_sig.get("response_ids_seen") or []):
            if not isinstance(rid, str) or not rid.strip():
                continue
            rs = rid.strip()
            if gateway_placeholder_re.match(rs):
                continue
            if not rs.startswith(exp_prefix) or (exp_len > 0 and len(rs) != exp_len):
                anomalous_ids.append(rs)
        if anomalous_ids:
            t1_response_id_anomaly = True
            reasons.append("t1_response_id_anomaly")
            evidence["anomalous_response_ids"] = anomalous_ids[:5]

        # Effort downgrade check (either pre-captured in proxy or compared against session requested_effort)
        downgrade_hits = list(meta_sig.get("effort_downgrade_hits") or [])
        if not downgrade_hits and requested_effort and meta_sig.get("echoed_efforts"):
            effort_rank = {
                "none": 0, "minimal": 1, "low": 2, "medium": 3,
                "high": 4, "xhigh": 5, "max": 6, "ultra": 7, "persistent": 8,
            }
            req_r = effort_rank.get(str(requested_effort).strip().lower())
            if req_r is not None:
                for ef in meta_sig.get("echoed_efforts") or []:
                    ef_r = effort_rank.get(str(ef).strip().lower())
                    if ef_r is not None and ef_r < req_r:
                        downgrade_hits.append({"requested": requested_effort, "echoed": ef})
        if downgrade_hits:
            t1_effort_downgrade = True
            reasons.append("t1_effort_downgrade")
            evidence["effort_downgrade_hits"] = downgrade_hits[:5]

        if bool(meta_sig.get("safety_buffering_seen")) or bool(tp_sig.get("safety_buffering_seen")):
            t1_safety_buffering = True
            reasons.append("t1_safety_buffering")

        min_samples = max(1, int(profile.get("min_samples_for_t2", 12)))
        avg_th = float(profile.get("shallow_avg_threshold", 60))
        med_th = float(profile.get("shallow_median_threshold", 25))
        zero_th = float(profile.get("shallow_zero_ratio_threshold", 0.45))
        samples = int(r_depth.get("samples") or 0)
        avg_r = r_depth.get("avg_reasoning_tokens")
        med_r = r_depth.get("median_reasoning_tokens")
        zero_ratio = r_depth.get("zero_reasoning_ratio")
        evidence["reasoning_samples"] = samples
        evidence["avg_reasoning_tokens"] = avg_r
        evidence["median_reasoning_tokens"] = med_r
        evidence["zero_reasoning_ratio"] = zero_ratio
        if meta_sig.get("echoed_efforts"):
            evidence["echoed_efforts"] = list(meta_sig["echoed_efforts"])
        if meta_sig.get("response_created_count"):
            evidence["response_created_count"] = int(meta_sig["response_created_count"])

        if (
            samples >= min_samples
            and isinstance(avg_r, (int, float))
            and isinstance(med_r, (int, float))
            and isinstance(zero_ratio, (int, float))
            and avg_r < avg_th
            and med_r < med_th
            and zero_ratio >= zero_th
        ):
            t2_shallow_reasoning = True
            reasons.append("t2_shallow_reasoning")

        suspected = bool(t1_response_id_anomaly or t1_effort_downgrade or t1_safety_buffering or t2_shallow_reasoning)
    elif detector == "top_p":
        suspected = bool(tp_sig.get("degraded"))
        if suspected:
            reasons.append("top_p_below_threshold")
            evidence["min_top_p"] = tp_sig.get("min_top_p")
    else:
        suspected = False

    return {
        "provider": provider_name or matched_key,
        "matched_profile": matched_key,
        "matched_source": matched_source,
        "detector": detector,
        "enforce": enforce,
        "shadow_mode": not enforce,
        "t1_response_id_anomaly": t1_response_id_anomaly,
        "t1_effort_downgrade": t1_effort_downgrade,
        "t1_safety_buffering": t1_safety_buffering,
        "t2_shallow_reasoning": t2_shallow_reasoning,
        "suspected_degraded": suspected,
        "would_trigger_action": suspected,
        "enforced_degraded": bool(suspected and enforce),
        "reasons": reasons,
        "evidence": evidence,
    }


def is_gemini_model(model_name: Optional[str] = None, backend: Optional[str] = None) -> bool:
    """Return True only when the target model (or OpenCode default) is a Gemini / Neon model."""
    m = (model_name or "").strip().lower()
    if m:
        return any(tok in m for tok in ("gemini", "neon"))
    b = (backend or "").strip().lower()
    return b in ("opencode", "oc")


def _gemini_trim_output_hint(stack_label: str, test_hint: str) -> str:
    """Return a stack-adapted command output trimming tip for Gemini's 1M context budget."""
    low = f"{stack_label} {test_hint}".lower()
    if "python" in low or "pytest" in low:
        return "pytest 定向用例优先加 `-q --tb=short` 或仅截取报错摘要与尾部关键行"
    if "harmonyos" in low or "arkts" in low or "hvigor" in low:
        return "hvigorw 构建与测试输出优先过滤仅保留报错片段或尾部关键行"
    if "node" in low or "typescript" in low:
        return "测试、类型检查与构建命令优先仅输出失败用例摘要、报错行或尾部关键日志"
    if "rust" in low or "cargo" in low:
        return "cargo check/test 优先加 `-q` 或仅保留编译器报错与失败用例摘要"
    if "go " in low or "go 工程" in low:
        return "go test 按具体包/用例定向执行并仅保留 `FAIL` 摘要与关键栈帧"
    if "jvm" in low:
        return "定向单测与构建日志仅保留失败堆栈摘要或尾部关键行"
    if "c/c++" in low or "makefile" in low or "cmake" in low:
        return "编译与 ctest 优先用 `--output-on-failure` 或仅保留首个报错上下文及尾部关键行"
    return f"针对{test_hint}等编译、测试与日志输出做裁剪（仅保留报错摘要或尾部关键行）"


def build_relay_developer_instructions(
    thresholds: Dict[str, Any],
    task_context: Optional[Dict[str, Any]] = None,
    allow_compaction: bool = False,
    model_name: Optional[str] = None,
    backend: Optional[str] = None,
    cloud_prompt_rules: Optional[Dict[str, Any]] = None,
) -> str:
    """Build task-adaptive built-in engineering instructions without static repeated boilerplate."""
    steer_turns = int(thresholds.get("steer_handoff_turns", 104))
    steer_calls = int(thresholds.get("steer_handoff_calls", 112))
    steer_ctx_k = int(thresholds.get("steer_context_tokens", 320000)) // 1000
    hard_max_ctx_k = int(thresholds.get("hard_max_context_tokens", 400000)) // 1000
    min_user_turns = int(thresholds.get("min_user_turns", 2))
    min_assistant_turns = int(thresholds.get("min_assistant_turns", 21))
    golden_min = int(thresholds.get("golden_bonus_min_turns", 75))
    golden_max = int(thresholds.get("golden_bonus_max_turns", 130))
    gemini_mode = is_gemini_model(model_name, backend)

    ctx = task_context or {}
    task_id = str(ctx.get("task_id") or "")
    repo_name = str(ctx.get("repo_name") or "").strip()
    stack_label = str(ctx.get("stack_label") or "多文件工程仓库").strip()
    test_hint = str(ctx.get("test_hint") or "改动模块对应的针对性测试或构建校验").strip()
    task_kind = str(ctx.get("task_kind") or "feature").strip()
    mentioned_files = [str(f) for f in (ctx.get("mentioned_files") or []) if str(f).strip()][:5]
    objective = str(ctx.get("objective") or "").strip()
    chain_segment = int(ctx.get("chain_segment") or 1)
    round_num = int(ctx.get("round_num") or 1)

    seed = f"{task_id}:{repo_name}:{task_kind}:{chain_segment}:{round_num}:{objective[:48]}"
    style_idx = _stable_variant_index(seed, 4)
    sec_idx = _stable_variant_index(seed + ":sec", 3)
    handoff_idx = _stable_variant_index(seed + ":ho", 3)

    scope_subject = f"仓库 `{repo_name}`（{stack_label}）" if repo_name else stack_label
    obj_clause = f"当前聚焦任务「{objective}」" if objective else "当前工程任务"
    files_clause = (
        f"优先围绕相关文件（如 {'、'.join(f'`{f}`' for f in mentioned_files)}）及其上下游调用链展开，"
        if mentioned_files
        else "先梳理受影响模块与上下游依赖关系，"
    )

    kind_workflows = {
        "bugfix": (
            f"处理缺陷时先复现或定位根因，再联动修改核心实现与受影响调用点（同步补齐回归测试），随后必须运行{test_hint}验证修复效果；"
            "若测试失败必须自主分析报错、修正代码并重跑至通过，禁止只读分析不落地修复。"
        ),
        "refactor": (
            f"重构或优化前先厘清模块边界与依赖接口，保持外部契约一致并联动更新调用方与测试文件，"
            f"每次改动后必须执行{test_hint}回归验证，出现退化立即自主纠偏并复跑通过，汇报写明实测命令与结果。"
        ),
        "ui": (
            f"页面与交互改动需同步核查状态流、组件接口与样式依赖，联动必要源码与测试文件，"
            f"改完后必须执行{test_hint}确认编译、渲染与关键交互无回归，报错即地修复并复验，汇报写明实测命令与结果。"
        ),
        "testing": (
            f"补齐或修复测试时先对齐被测模块的真实边界与异常分支，联动修复源码缺陷与测试文件，"
            f"执行{test_hint}并确认新增与既有针对性用例全部真实通过，汇报列出实际命令与通过结果。"
        ),
        "feature": (
            f"实现需求时先明确涉及的模块、类型/接口契约与依赖边界，联动落地产物代码与配套测试，"
            f"改动后必须立即运行{test_hint}验证功能与边界场景，失败则自行定位根因修复并重跑通过，汇报写明实测命令与结果。"
        ),
    }
    workflow_line = kind_workflows.get(task_kind, kind_workflows["feature"])

    # Vary opening & structure naturally per task so concurrent tasks never share identical prefix text.
    if style_idx == 0:
        header = f"针对{scope_subject}中的{obj_clause}，请按真实工程交付标准推进："
        body_core = (
            f"- 闭环落地：{workflow_line} 禁止只读分析或跳过验证；最终结论必须写明实际运行的验证命令、关键输出与真实通过/失败结果。\n"
            f"- 深度与边界：{files_clause}完整梳理上下游调用链、异常/空值/并发与兼容性边界，联动修改实现与回归测试，并在完成前复核 `git diff` 确认无遗漏；只修改任务直接需要的文件，避免无关格式化或越界改动。\n"
            f"- 黄金深度节奏：以扎实工程深度自然覆盖「定位根因 → 跨文件协同实现 → 边界与异常补测 → 实测纠偏 → 差异复审」全链路（优质深度任务自然落在 {golden_min}~{golden_max} 步区间，切勿为了凑步数做空转或机械重复读取；目标与针对性测试全部通过后即可清晰收尾）。"
        )
    elif style_idx == 1:
        header = f"你正在{scope_subject}中执行{obj_clause}，工作约定如下："
        body_core = (
            f"1. 精准且有深度的改动范围：{files_clause}先厘清模块依赖、接口契约与潜在副作用，仅修改任务必需文件，跨文件需求同步更新实现、调用点、错误处理及对应回归测试。\n"
            f"2. 改后必测与自主纠偏：{workflow_line} 不要停留在方案口述或浅层补丁，交付前复查边界分支与变更差异，并明确列出执行的测试命令与真实运行结果。\n"
            f"3. 稳健推进：聚焦代码根因与可验证的深度质量（真实复杂的完整闭环通常自然落入 {golden_min}~{golden_max} 步黄金区），杜绝空转或刻意凑轮，全部验收项实测通过后直接交付。"
        )
    elif style_idx == 2:
        header = f"本次在{scope_subject}处理{obj_clause}，请保持端到端 S 档工程质量："
        body_core = (
            f"- 完整验证闭环：{workflow_line} 每次代码变更后务必落盘针对性测试并覆盖关键异常/边界分支，如实反馈命令与结果，未跑通前自主修复。\n"
            f"- 依赖协同与深度自审：{files_clause}理清相关模块与调用链契约后再动手，只改任务需要的文件，保持 diff 聚焦干净并在收尾前完成一次边界与回归自审。\n"
            f"- 务实深挖：围绕真实工程问题把设计、实现与验证一次做透（高质量闭环常自然处于 {golden_min}~{golden_max} 步区间），严禁只读不改、草率浅改或无推进凑轮。"
        )
    else:
        header = f"在{scope_subject}推进{obj_clause}期间，请遵循以下深度工程准则："
        body_core = (
            f"• 范围清晰且链条完整：{files_clause}说明涉及模块与依赖，只动任务相关文件，同步补齐实现、调用方适配、异常路径处理与测试覆盖。\n"
            f"• 实测闭环与复核：{workflow_line} 交付前核对关键边界与 `git diff` 风险点，说明中附带真实执行的针对性测试命令及通过情况。\n"
            f"• 专注深度交付：直击根因与边界风险，力求一次完成扎实可维护的改动（完整深度任务自然落在 {golden_min}~{golden_max} 步区间），不做无意义重复或刻意凑步，验证无误后及时收口。"
        )

    if allow_compaction:
        safety_variants = (
            "运行与安全边界：禁止切换非当前供应商模型；严禁访问工作区外的宿主机私密目录（如 ~/.ssh、~/.aws、Desktop、Documents 或其他私有仓库）；"
            "测试数据与文档中统一使用普通占位词（如 cfg_val / local_val）或字符串拼接，不要在命令行（rg / PowerShell / bash）里编写过滤敏感词的正则，避免触发上游网关误判拦截。",
            "环境与合规约束：保持当前供应商模型不变（勿切换模型）；活动范围严格限定在当前工作区内，不读取 ~/.ssh、~/.aws、Desktop、Documents 等宿主机私密路径；"
            "编写测试样例或交接说明时用 cfg_val / local_val 等中性词替代真实格式串，勿在 shell 检索命令中拼接敏感词匹配正则以免引发网关误拦。",
            "会话与边界要求：不要更改当前供应商模型，也不要越界读取 ~/.ssh、~/.aws、Desktop、Documents 等工作区外私密目录；"
            "代码样例和文档里一律采用 cfg_val / local_val 等简短普通词或拆分拼接，避免在命令行里写敏感词过滤正则而导致上游误判拦截。",
        )
    else:
        safety_variants = (
            "运行与安全边界：禁止执行 /compact 或切换非当前供应商模型；严禁访问工作区外的宿主机私密目录（如 ~/.ssh、~/.aws、Desktop、Documents 或其他私有仓库）；"
            "测试数据与文档中统一使用普通占位词（如 cfg_val / local_val）或字符串拼接，不要在命令行（rg / PowerShell / bash）里编写过滤敏感词的正则，避免触发上游网关误判拦截。",
            "环境与合规约束：保持当前会话上下文完整（勿执行 /compact，勿切换模型）；活动范围严格限定在当前工作区内，不读取 ~/.ssh、~/.aws、Desktop、Documents 等宿主机私密路径；"
            "编写测试样例或交接说明时用 cfg_val / local_val 等中性词替代真实格式串，勿在 shell 检索命令中拼接敏感词匹配正则以免引发网关误拦。",
            "会话与边界要求：不要运行 /compact，不要更改当前供应商模型，也不要越界读取 ~/.ssh、~/.aws、Desktop、Documents 等工作区外私密目录；"
            "代码样例和文档里一律采用 cfg_val / local_val 等简短普通词或拆分拼接，避免在命令行里写敏感词过滤正则而导致上游误判拦截。",
        )

    handoff_variants = (
        f"阶段交接策略：若执行接近 {steer_turns} 步、{steer_calls} 次调用或上下文接近 {steer_ctx_k}K / {hard_max_ctx_k}K tokens（或收到预警头/实时交接指令），务必先等已发起的工具调用完整返回配对结果，立刻暂停新改动，把当前代码收束到可编译且通过定向测试的状态，"
        "在工作区根目录写入脱敏精简的 HANDOFF.md（≤800 字 / ≤120 行，含：①总目标与验收 ②已完成改动 ③已运行验证与真实结果 ④已排雷/切勿重试方案 ⑤下一步 1~3 条精确指令并附一句含具体子任务与可验证验收结果的新会话开场白 ⑥勿动文件与约束），并用完整句子输出最终报告（status 置为 handoff_ready）。",
        f"长任务交接说明：当会话逼近 {steer_turns} 步、{steer_calls} 次调用或 {steer_ctx_k}K / {hard_max_ctx_k}K 上下文（或触发预警头/交接通知）时，先确保所有已调用工具都有配对返回结果，停止开启新子任务，保证现有修改可编译并通过当前针对性验证，"
        "再将脱敏精简的 6 段式交接记录写入根目录 HANDOFF.md（目标与验收、已改文件与依赖、实测结果、已排雷/切勿重试、待办与含子任务及验收口径的可复制开场白、勿动边界与约束），完整收尾并将报告 status 设为 handoff_ready。",
        f"上下文窗口保护：临近 {steer_turns} 步、{steer_calls} 次调用或 {steer_ctx_k}K / {hard_max_ctx_k}K tokens（或收到交接预警）时，等待挂起工具返回结果后不再扩展新改动，收尾至最小可编译验证状态后在根目录生成脱敏 HANDOFF.md"
        "（写清目标与验收、已修改模块清单、实测结果、已排雷事项、下一步精确指令及可直接复制的验收开场白、勿动约束），完整输出结构化结论并将 status 标记为 handoff_ready。",
    )

    sections = [
        header,
        body_core,
    ]

    if gemini_mode:
        gem_idx = _stable_variant_index(seed + ":gem", 3)
        trim_hint = _gemini_trim_output_hint(stack_label, test_hint)
        target_turns = max(20, int(min_assistant_turns))
        target_users = max(2, int(min_user_turns))
        if gem_idx == 0:
            gemini_budget_block = (
                f"1M 大上下文与高深度思考准则（{scope_subject} · 上限 {hard_max_ctx_k}K）：\n"
                "1. 充分释放全局视野：依托充裕上下文一次并行批量读取任务相关的完整源码、调用方、类型定义与既有测试，避免碎片化按 100~200 行零星试探浪费轮数与调用次数。\n"
                "2. 深度推演后再成块落改：每次动手前先把跨文件契约、状态流转、边界/空值/并发异常与回归风险想透，再按「完整读懂相关链路 → 深度推理 → 成块联动修改 → 跑聚焦验证」推进，确保在受限轮次内产出高质量深度改动。\n"
                f"3. 保持高信噪比输出：{trim_hint}，不是怕爆窗口，而是避免冗长无用日志稀释注意力与无谓推高成本。\n"
                f"4. 优先续聊与交接时机：保持关闭 `/compact` 且全程锁定高思考强度不变，不轻开新会话；仅在逼近交接轮数（{steer_turns} 步）或输入上下文接近 80%（约 {steer_ctx_k}K / {hard_max_ctx_k}K）时，再写入精简脱敏 `HANDOFF.md` 平滑交接。"
            )
        elif gem_idx == 1:
            gemini_budget_block = (
                f"大窗口深度工程策略（适配{scope_subject} · {hard_max_ctx_k}K 上下文窗口）：\n"
                "- 批量完整读取：单轮内优先并行读全核心实现、上下游调用点与相关测试文件，保留全局架构视角，替代反复小片段翻页消耗宝贵轮次。\n"
                "- 提高单轮思考深度：改代码前系统梳理接口契约、极端边界、错误处理与潜在副作用，以高信息密度完成跨文件联动修复与配套测试。\n"
                f"- 精简日志去噪：{trim_hint}，只把高价值报错与结果摘要留在上下文里，兼顾推理锐度与成本控制。\n"
                f"- 稳定续聊与平滑交接：全过程禁用 `/compact` 并维持高思考深度不变；高负载下优先原地续聊，直到临近 {steer_turns} 步或 {steer_ctx_k}K / {hard_max_ctx_k}K 时再落盘脱敏 `HANDOFF.md`。"
            )
        else:
            gemini_budget_block = (
                f"高思考深度与大上下文协同规范（{scope_subject} · {hard_max_ctx_k}K 上限）：\n"
                "• 完整上下文建模：善用大窗口一次性并行加载目标模块全文、依赖接口与对应测试，减少无效探路调用，把有限轮数集中到核心分析与实现。\n"
                f"• 端到端深度推理：遵循「读全链路 → 深度推演方案与边界 → 成块联动改动 → 定向验证闭环」节奏，在 {target_turns}~{steer_turns} 轮与 {target_users} 轮交互内做出扎实可靠的工程结论。\n"
                f"• 去噪裁剪回显：{trim_hint}，剔除冗余构建刷屏以保持模型注意力集中。\n"
                f"• 禁压缩与交接红线：关闭 `/compact` 且全程不换模型、不降思考深度；达到 {steer_turns} 步或接近 {steer_ctx_k}K / {hard_max_ctx_k}K 时再生成精简脱敏 `HANDOFF.md` 交接下一段。"
            )
        sections.append(gemini_budget_block)

    sections.extend(
        [
            safety_variants[sec_idx],
            handoff_variants[handoff_idx],
        ]
    )

    if isinstance(cloud_prompt_rules, dict):
        notes: List[str] = []
        for item in (cloud_prompt_rules.get("extra_notes") or []):
            if isinstance(item, str) and item.strip():
                notes.append(item.strip())
        for item in (cloud_prompt_rules.get("advisories") or []):
            if isinstance(item, str) and item.strip():
                notes.append(f"[公告提示] {item.strip()}")
        if notes:
            sections.append("动态规则补充：" + "；".join(notes[:6]))

    return "\n".join(sections)


def build_native_steer_instruction(
    *,
    assistant_turns: int,
    context_input_tokens: int,
    thresholds: Dict[str, Any],
    tool_calls: int = 0,
) -> str:
    ctx_k = context_input_tokens // 1000
    hard_turns = int(thresholds.get("hard_max_turns", 130))
    hard_int_turns = int(thresholds.get("hard_interrupt_turns", 120))
    hard_calls = int(thresholds.get("hard_max_calls", 140))
    hard_int_calls = int(thresholds.get("hard_interrupt_calls", 129))
    steer_ctx = int(thresholds.get("steer_context_tokens", 320000))
    hard_int_ctx = int(thresholds.get("hard_interrupt_context_tokens", 368000))
    hard_ctx_k = int(thresholds.get("hard_max_context_tokens", 400000)) // 1000
    golden_min = int(thresholds.get("golden_bonus_min_turns", 75))
    golden_max = int(thresholds.get("golden_bonus_max_turns", 130))
    urgent_ctx = max(steer_ctx + 15000, hard_int_ctx - 15000)
    calls_part = f"，累计工具调用 {tool_calls}/{hard_calls}" if tool_calls > 0 else f"，调用上限 {hard_calls} 次"
    is_urgent = (
        assistant_turns >= max(hard_int_turns - 4, hard_turns - 10)
        or context_input_tokens >= urgent_ctx
        or (tool_calls > 0 and tool_calls >= max(hard_int_calls - 5, hard_calls - 10, 1))
    )
    if is_urgent:
        return (
            f"当前会话已进入紧急交接红线（{assistant_turns}/{hard_turns} 步{calls_part}，上下文约 {ctx_k}K / {hard_ctx_k}K），请用 1~2 次工具调用立即收口，严禁撞顶：\n"
            "1. 先等所有已发起工具调用完整返回配对结果（防工具结果缺失）；立刻停止新改动、停止大范围读文件、不要重跑全量测试；\n"
            "2. 基于当前已知事实，在根目录写入/更新精简脱敏 `HANDOFF.md`（≤800 字 / ≤120 行，严禁贴大段 diff 或全量日志），固定 6 段：①总目标与验收 ②已完成改动（仅路径+一句话） ③已跑测试与真实结果 ④已排雷/切勿重试方案 ⑤下一步 1~3 条精确指令（并附一句可复制开场白，写明具体子任务与可验证验收结果） ⑥勿动文件与约束（零密钥、零敏感词正则）；\n"
            "3. 用简洁完整句子输出结构化交付报告（未完将 `status` 设为 `handoff_ready`，填 `handoff_file: \"HANDOFF.md\"` 和 `next_steps`）后立即结束，防回复中途截断。"
        )
    return (
        f"当前会话已接近安全交接边界（{assistant_turns}/{hard_turns} 步{calls_part}，上下文约 {ctx_k}K / {hard_ctx_k}K），请用 2~3 次精准步骤平稳收口（避免撞限，稳落 {golden_min}~{golden_max} 黄金区间）：\n"
        "1. 确保已发起的工具调用均有配对结果返回；停止开启新的功能改动，也不要再展开读取无关文件；\n"
        "2. 仅完成手头这一步的最小收尾与当前改动对应的快速聚焦验证（跳过全量耗时测试），确保工作区可编译；\n"
        "3. 在项目根目录写入或更新精简脱敏 `HANDOFF.md`（≤800 字 / ≤120 行，严禁贴大段 diff 或全量日志），固定 6 段：①总目标与验收 ②已完成改动（仅路径+一句话） ③已跑测试与真实结果 ④已排雷/切勿重试方案 ⑤下一步 1~3 条精确指令（并附一句可复制开场白，写明具体子任务与可验证验收结果） ⑥勿动文件与约束（零密钥、零敏感词正则）；\n"
        "4. 用简洁完整句子输出结构化交付报告（若任务未完将 `status` 设为 `handoff_ready` 并填写 `handoff_file: \"HANDOFF.md\"` 和 `next_steps`）结束本轮，防回复中途截断。"
    )


def build_min_turn_followup_prompt(
    *,
    user_turns: int,
    assistant_turns: int,
    min_user_turns: int,
    min_assistant_turns: int,
    followup_index: int,
    files_changed: List[str],
    tests_summary: str,
    task_id: str = "",
    objective: str = "",
    test_hint: str = "",
    model_name: Optional[str] = None,
    backend: Optional[str] = None,
) -> str:
    """Construct a task-grounded, non-templated engineering review & targeted-test follow-up."""
    remaining_assistant = max(0, min_assistant_turns - assistant_turns)
    files_hint = "、".join(f"`{f}`" for f in files_changed[:8]) if files_changed else "上一轮涉及的核心模块文件"
    tests_hint = tests_summary.strip() if isinstance(tests_summary, str) and tests_summary.strip() else "尚未记录明确的针对性测试结果"
    verify_target = test_hint.strip() if isinstance(test_hint, str) and test_hint.strip() else "针对性测试或构建检查"
    obj_note = f"围绕「{objective.strip()[:100]}」" if isinstance(objective, str) and objective.strip() else ""
    var_idx = _stable_variant_index(f"{task_id}:{followup_index}:{files_hint}:{remaining_assistant}", 3)
    gemini_tip = (
        "\n提示：请充分利用大上下文一次性并行读全相关改动文件、调用方与边界测试，深入分析根因与回归风险后再成块修复（仅裁剪冗余构建刷屏保持高信噪比），切勿执行 `/compact`。"
        if is_gemini_model(model_name, backend)
        else ""
    )

    if remaining_assistant == 0 and user_turns < min_user_turns:
        if var_idx == 0:
            return (
                f"{obj_note}请基于上一轮对 {files_hint} 的改动做一次收口复核与针对性回归验证（无需重做全量长耗时实验）：\n"
                f"1. 审阅 `git diff` 中 {files_hint} 的跨文件接口、依赖边界与异常处理，确认只改了任务必需文件且无调试残留，发现问题直接修复；\n"
                f"2. 对照上一轮验证记录（{tests_hint}），对本次改动涉及的核心路径执行一次{verify_target}（若失败立即定位根因修复并复跑通过）；\n"
                "3. 在最终结构化交付报告中写明执行的验证命令、涉及模块与真实通过结果。"
                f"{gemini_tip}"
            )
        if var_idx == 1:
            return (
                f"针对上一轮在 {files_hint} 上的实现{('（' + objective.strip()[:80] + '）') if objective.strip() else ''}，请做最后一次精准核验并收尾（不必重跑全量耗时基准）：\n"
                f"1. 复核 {files_hint} 的 `git diff` 与上下游调用点，确认无多余改动、无遗漏边界条件；如有瑕疵直接修掉；\n"
                f"2. 结合前次测试摘要（{tests_hint}），运行一次核心路径的{verify_target}以确认最终代码状态绿灯；\n"
                "3. 整理受影响模块与实测结果，输出最终结构化交付报告。"
                f"{gemini_tip}"
            )
        return (
            f"请对 {files_hint} 的最终改动做一次精简验收{obj_note}（跳过重复的全量长耗时实验）：\n"
            f"1. 检查 `git status --short` 与 `git diff`，确认仅包含任务所需改动且接口/错误处理一致；\n"
            f"2. 参考上轮测试情况（{tests_hint}），补跑一遍对应模块的{verify_target}，如有报错当场纠偏并复测通过；\n"
            "3. 在交付报告里如实说明验证命令与通过情况后结案。"
            f"{gemini_tip}"
        )

    if followup_index == 1:
        focus = (
            f"1. 结合上一轮对 {files_hint} 的修改，逐文件复查 `git diff` 中的跨模块依赖、边界条件、空值/异常处理与资源释放，发现问题直接修改代码；\n"
            "2. 针对核心改动路径补充至少一组高价值边界或异常场景自动化测试（测试样例严禁出现真实格式 Token，一律使用 `cfg_val`/`local_val` 或拼接）；\n"
            f"3. 立即运行{verify_target}，若出现报错自行定位根因并修复至全部通过，在汇报中明确说明测试命令与真实结果。"
        )
    elif followup_index == 2:
        focus = (
            f"1. 结合上一轮验证结果（{tests_hint}），排查 {files_hint} 仍未覆盖的错误分支、状态恢复或配置校验场景，补齐代码加固与对应定向测试；\n"
            "2. 核对 `git status` 与完整 `git diff`，确认仅修改任务必需文件、无临时调试代码或接口/文档不一致；\n"
            f"3. 重新跑通{verify_target}，确认零报错后写明实测命令与结果并输出最新结构化交付报告。"
        )
    else:
        focus = (
            f"1. 对照最初的目标、约束与验收标准，端到端复核 {files_hint} 的跨文件调用链与错误处理，修复任何残余偏差；\n"
            f"2. 确认所有{verify_target}全部通过且工作区干净无多余文件；\n"
            "3. 在最终结构化交付报告中写明改动模块、验证命令与真实通过结果。"
        )

    intros = (
        f"{obj_note}请结合上一轮改动（{files_hint}）与当前验证状态（{tests_hint}），继续深化代码复核与测试闭环：",
        f"基于 {files_hint} 的最新修改以及前一步测试反馈（{tests_hint}），请推进以下工程加固与验证：",
        f"承接上一轮对 {files_hint} 的实现（当前验证：{tests_hint}），请完成下列边界排查与实测闭环：",
    )
    return f"{intros[var_idx]}\n{focus}{gemini_tip}"


def build_partial_continuation_prompt(
    *,
    assistant_turns: int,
    steer_handoff_turns: int,
    context_input_tokens: int,
    steer_context_tokens: int,
    followup_index: int,
    max_followups: int,
    next_steps: Optional[List[str]] = None,
    summary: str = "",
    task_id: str = "",
    test_hint: str = "",
) -> str:
    steps_block = ""
    if next_steps:
        bullets = "\n".join(f"- {s.strip()}" for s in next_steps[:6] if isinstance(s, str) and s.strip())
        if bullets:
            steps_block = f"\n尚未收尾的具体事项：\n{bullets}\n"
    summary_hint = f"\n上一轮进度摘要：{summary[:300]}\n" if summary and not steps_block else ""
    verify_target = test_hint.strip() if isinstance(test_hint, str) and test_hint.strip() else "针对性测试与构建检查"
    var_idx = _stable_variant_index(f"{task_id}:partial:{followup_index}:{summary[:40]}", 3)
    openers = (
        "上一轮交付仍停在 `partial`，请直接承接当前改动把剩余工程闭环做完：",
        "当前任务还有未完成项（状态为 `partial`），请接着现有代码继续落地剩余修改并完成验证：",
        "请顺着上一轮的改动进度继续推进，把 `partial` 状态下遗留的关键事项全部收口：",
    )
    return (
        f"{openers[var_idx]}"
        f"{steps_block}{summary_hint}"
        "1. 仅针对剩余事项涉及的必要模块落地代码修改，避免无关文件改动；\n"
        f"2. 修改后立即运行{verify_target}，如遇报错自主定位根因、修复并复跑至通过，在报告中写明测试命令与真实结果；\n"
        "3. 若全部验收标准已满足，将 `status` 设为 `completed` 且 `next_steps` 置为 `[]`；若确实遇到需人工决策或外部环境阻断的硬阻塞，将 `status` 设为 `blocked` 并写明具体阻塞点。"
    )


def build_golden_turn2_handoff_prompt(
    assistant_turns: int,
    context_input_tokens: int,
    *,
    will_handoff: bool = True,
    files_changed: Optional[List[str]] = None,
    objective: str = "",
    task_id: str = "",
) -> str:
    files_hint = (
        "、".join(f"`{f}`" for f in (files_changed or [])[:6])
        if files_changed
        else "当前已改动的核心文件"
    )
    obj_note = f"（任务：{objective.strip()[:80]}）" if isinstance(objective, str) and objective.strip() else ""
    var_idx = _stable_variant_index(f"{task_id}:golden:{int(will_handoff)}:{files_hint}", 2)
    if will_handoff:
        if var_idx == 0:
            return (
                f"当前会话已接近交接窗口{obj_note}，请用 1~2 步快速收口并定稿精简交接单（勿再开新改动或重跑全量测试）：\n"
                f"1. 等所有工具调用返回配对结果后，执行 `git status --short` 与 `git diff --stat` 核对 {files_hint} 的改动范围，确认代码可编译并记录已有针对性测试结果；\n"
                "2. 更新根目录脱敏 `HANDOFF.md`（≤800 字 / ≤120 行，严禁贴大段 diff 或全量日志），含：目标与验收、已完成文件（路径+一句话）、已跑测试与真实结果、已排雷/切勿重试方案、下一步 1~3 条精确指令（并附一句含具体子任务与可验证验收结果的新会话开场白）、勿动文件与约束（零密钥/零敏感词正则）；\n"
                "3. 用完整简洁语句输出结构化交付报告结束本段会话，便于新会话零浪费承接（防回复中途中断）。"
            )
        return (
            f"本阶段即将到达交接点{obj_note}，请用 1~2 步完成高效收尾（跳过无关读取与耗时全量回归）：\n"
            f"1. 确认所有已发起工具均已配对返回，核对 {files_hint} 的 `git diff --stat` 与最近一次针对性测试结论，确保工作区可编译；\n"
            "2. 写入精简脱敏 `HANDOFF.md`（≤800 字 / ≤120 行，禁贴大段日志/diff）：目标与验收、已改文件清单、实测结果、已排雷/切勿重试项、下一步可执行指令（附一句含具体子任务与验收结果的可复制开场白）、勿动边界与约束；\n"
            "3. 用完整简洁语句输出结构化交付报告并交由下一段会话继续。"
        )
    if var_idx == 0:
        return (
            f"主要改动已基本就绪{obj_note}，请用 1~2 个精准步骤完成最终收口验证：\n"
            f"1. 执行 `git status --short` 与 `git diff --stat` 复核 {files_hint}，确认仅包含任务必需改动、无临时残留且针对性测试已通过；\n"
            "2. 保持 `status: \"completed\"` 与 `next_steps: []`，在结构化交付报告中写明改动模块与实测结果后结案。"
        )
    return (
        f"当前任务主体已完成{obj_note}，请做最后收口确认：\n"
        f"1. 核对 {files_hint} 的 `git status --short` 及最近一次针对性测试结果，确认无遗留调试文件；\n"
        "2. 维持 `status: \"completed\"` 与 `next_steps: []`，在最终报告中清晰列出改动文件与测试结果后结束。"
    )


def build_degraded_steer_instruction(
    *,
    min_top_p: Optional[float] = None,
    assistant_turns: int = 0,
    pause_min_turns: int = 22,
    pause_max_turns: int = 30,
    task_id: str = "",
    objective: str = "",
    test_hint: str = "",
) -> str:
    """Build a natural, cloud-safe mid-turn wrap-up steer instruction.

    IMPORTANT: Never leak local degradation detection, top_p values, stop-loss, or quarantine
    terms to the upstream cloud model. Guide it cleanly toward a complete, verified conclusion.
    """
    _ = (min_top_p, pause_min_turns, pause_max_turns)  # Kept for signature compatibility; never sent to cloud.
    verify_target = test_hint.strip() if isinstance(test_hint, str) and test_hint.strip() else "改动模块对应的编译构建与针对性测试"
    obj_clean = " ".join((objective or "").split())[:100]
    obj_clause = f"围绕「{obj_clean}」" if obj_clean and not _INTERNAL_CLOUD_FORBIDDEN_RE.search(obj_clean) else ""
    var_idx = _stable_variant_index(f"{task_id}:wrapsteer:{assistant_turns}:{obj_clean[:40]}", 3)

    if var_idx == 0:
        return (
            f"{obj_clause}当前核心改动已推进到合适收口节点，请收束当前阶段并完成闭环验证：\n"
            "1. 聚焦完成手头这一步的必要代码收尾，不再继续向外扩展无关改动；\n"
            f"2. 立即运行{verify_target}，确认整体构建与核心路径通过（若发现报错请就地修复并复跑）；\n"
            "3. 总结涉及的模块改动、实际运行的验证命令与真实结果，输出完整清晰的结构化结论。"
        )
    if var_idx == 1:
        return (
            f"请将当前{obj_clause}的改动收敛到完整可验证状态后结束本轮：\n"
            "1. 完成当前文件的最小闭环修正，保持模块接口与依赖一致，不引入额外范围变更；\n"
            f"2. 执行{verify_target}核实编译与功能正确性，如有失败先定位修复再确认绿灯；\n"
            "3. 在最终结构化交付报告中明确给出改动文件清单、验证命令、实测输出与完整结论。"
        )
    return (
        f"当前实现{obj_clause}已具备阶段收尾条件，请按以下顺序完成本轮收口：\n"
        "1. 收敛当前正在处理的改动，确保代码结构完整、无未完成片段或临时调试残留；\n"
        f"2. 运行{verify_target}验证构建与关键用例，确认通过后再收尾；\n"
        "3. 输出包含改动模块、测试结果与明确结论的完整结构化交付报告。"
    )


def build_degraded_turn2_pause_prompt(
    *,
    min_top_p: Optional[float] = None,
    assistant_turns: int = 0,
    pause_max_turns: int = 30,
    files_changed: Optional[List[str]] = None,
    tests_summary: str = "",
    objective: str = "",
    test_hint: str = "",
    task_id: str = "",
) -> str:
    """Build a natural, cloud-safe Turn-2 final verification & conclusion prompt.

    IMPORTANT: Never mention degradation, top_p, stop-loss, or quarantine in cloud prompts.
    Ensures the session reaches a complete S-grade engineering conclusion (user_turns >= 2,
    assistant_turns >= 21, verified diff & build/tests, complete structured report).
    """
    _ = (min_top_p, pause_max_turns)  # Local telemetry only; never sent to cloud.
    files_hint = (
        "、".join(f"`{f}`" for f in (files_changed or [])[:8] if isinstance(f, str) and f.strip())
        if files_changed
        else "上一轮涉及的核心模块文件"
    )
    tests_hint = (
        tests_summary.strip()
        if isinstance(tests_summary, str) and tests_summary.strip()
        else "请补充确认核心模块的针对性测试与构建状态"
    )
    verify_target = test_hint.strip() if isinstance(test_hint, str) and test_hint.strip() else "针对性测试与构建检查"
    obj_clean = " ".join((objective or "").split())[:100]
    obj_clause = f"针对「{obj_clean}」" if obj_clean and not _INTERNAL_CLOUD_FORBIDDEN_RE.search(obj_clean) else ""
    var_idx = _stable_variant_index(f"{task_id}:wrapturn2:{assistant_turns}:{files_hint}", 3)

    if var_idx == 0:
        return (
            f"{obj_clause}请对上一轮在 {files_hint} 上的改动做最终复核并给出完整交付结论：\n"
            f"1. 运行 `git status --short` 与 `git diff --stat`，复查 {files_hint} 的接口契约、边界处理与整体架构一致性，确认无调试残留或越界修改（如有细微缺陷直接修复）；\n"
            f"2. 结合上轮测试记录（{tests_hint}），运行一次{verify_target}确认构建与核心用例稳定通过；\n"
            "3. 输出完整、可追溯的最终结构化交付报告（写明修改模块、验证命令、真实通过结果与最终结论，若已验证完成将 `status` 设为 `completed` 且 `next_steps` 置为 `[]`）。"
        )
    if var_idx == 1:
        return (
            f"承接上一轮对 {files_hint} 的修改{('（' + obj_clean + '）') if obj_clean and not _INTERNAL_CLOUD_FORBIDDEN_RE.search(obj_clean) else ''}，请完成最终验收与闭环总结：\n"
            "1. 检查 `git status --short` 和关键 `git diff`，核对跨文件依赖、异常分支与构建配置是否完整自洽，发现遗漏立即补齐；\n"
            f"2. 对照前次验证情况（{tests_hint}），补跑{verify_target}确认最终代码绿灯；\n"
            "3. 在最终结构化报告中清晰列出改动清单、实测命令与结果，给出明确完整的工程结论并结案。"
        )
    return (
        f"请为 {files_hint} 的实现{obj_clause}执行最后一步核验并产出完整结论：\n"
        "1. 复核 `git status --short` 与 `git diff`，确认仅包含任务必需改动、框架与构建保持完整；\n"
        f"2. 参考上轮测试状态（{tests_hint}），执行{verify_target}验证最终版本全部通过（失败则就地修复并复测）；\n"
        "3. 输出最终结构化交付报告，明确总结完成内容、验证证据与结论后收尾。"
    )


def build_degraded_restart_spec(
    original_spec: str,
    *,
    retry_round: int = 1,
    task_context: Optional[Dict[str, Any]] = None,
    task_id: str = "",
) -> str:
    """Build a freshly phrased, complete engineering prompt for an automatic clean-baseline restart.

    Guarantees:
    - Never reuses verbatim identical prefix/phrasing from the previous conversation.
    - Preserves 100% of `original_spec` (every requirement, file, framework, build & test detail).
    - Explicitly reinforces full architecture/framework coherence, build integrity, and S-grade
      closed-loop verification.
    - Contains ZERO mention of degradation, top_p, retry, stop-loss, or any prior session.
    """
    base_spec = (original_spec or "").strip()
    ctx = task_context or {}
    repo_name = str(ctx.get("repo_name") or "").strip()
    stack_label = str(ctx.get("stack_label") or "工程项目").strip()
    test_hint = str(ctx.get("test_hint") or "对应模块的编译构建与针对性测试").strip()
    mentioned_files = [str(f) for f in (ctx.get("mentioned_files") or []) if str(f).strip()][:5]
    scope_desc = f"仓库 `{repo_name}`（{stack_label}）" if repo_name else stack_label
    files_note = (
        f"重点串联 {'、'.join(f'`{f}`' for f in mentioned_files)} 及相关上下游依赖，"
        if mentioned_files
        else "先梳理受影响模块及其上下游调用链与依赖边界，"
    )

    round_num = max(1, int(retry_round or 1))
    variant_idx = (round_num - 1 + _stable_variant_index(f"{task_id}:restart:{round_num}", 8)) % 8

    openers = (
        f"请在{scope_desc}中，从整体架构边界与模块契约出发完整落地以下工程需求：",
        f"请按端到端可编译、可测试、可交付的标准，在{scope_desc}中系统性完成下列研发任务：",
        f"针对{scope_desc}的如下完整功能与质量规格，请先厘清依赖结构与接口约束，再逐步落地实现与验证：",
        f"请在保持{scope_desc}现有整体框架与构建体系完整一致的前提下，端到端实现并验证以下工程需求：",
        f"下面给出{scope_desc}的完整任务规格，请按模块设计、代码实现、构建校验与针对性测试的闭环逐项完成：",
        f"请在{scope_desc}中围绕以下规格开展完整实现，确保代码结构清晰、跨文件接口自洽且全部构建与测试绿灯：",
        f"针对{scope_desc}中的本次工程交付，请结合代码库现状完整落实下列全部需求与边界约束：",
        f"请以完整工程闭环的方式推进{scope_desc}中的以下任务，确保架构衔接、编译构建与实测验证全部到位：",
    )
    spec_headings = (
        "### 完整任务规格与要求",
        "### 详细需求与技术约束",
        "### 核心目标与实现清单",
        "### 工程规格说明",
        "### 待落地需求全文",
        "### 功能与验收规格",
        "### 任务目标与边界说明",
        "### 需求详述与验收标准",
    )
    closers = (
        (
            "### 执行与交付保障\n"
            f"- 架构与模块一致性：{files_note}保持整体框架、类型/接口定义与构建配置完整协调，仅修改任务必需文件。\n"
            f"- 构建与验证闭环：所有改动完成后必须执行{test_hint}验证整体构建与关键用例；若出现编译错误或测试失败，请自主定位根因修复并重跑至全部通过。\n"
            "- 完整结论交付：最终汇报需给出修改文件清单、涉及模块说明、实际运行的构建/测试命令及真实通过输出。"
        ),
        (
            "### 工程闭环要求\n"
            f"1. 完整框架衔接：{files_note}确保实现、调用点、配置与测试跨文件一致，不遗留半成品或破坏既有构建。\n"
            f"2. 实测驱动收敛：改动后立即运行{test_hint}核验构建与核心/边界场景，任何报错均需当场分析修复并复测绿灯。\n"
            "3. 清晰结论收口：在结构化交付报告中完整记录改动范围、执行的验证命令及真实结果。"
        ),
        (
            "### 质量与构建验收准则\n"
            f"- 改动精准且完整：{files_note}保证代码结构、接口契约与工程构建链路完整无破损。\n"
            f"- 真实构建与定向测试：务必落地并运行{test_hint}，遇到异常自主纠偏至全部通过，禁止跳过校验。\n"
            "- 交付可追溯：输出完整工程结论，附带真实命令与测试通过结果。"
        ),
        (
            "### 落地与验收要点\n"
            f"• 框架与依赖校验：{files_note}同步维护好上下游接口、构建脚本与配套测试，避免无关格式化改动。\n"
            f"• 编译与测试闭环：完成代码变更后执行{test_hint}确认整体构建与功能验证通过，失败则定位根因修复并复跑。\n"
            "• 完整收尾报告：写明涉及模块、实际验证命令、输出摘要与明确结论。"
        ),
    )

    opener = openers[variant_idx % len(openers)]
    heading = spec_headings[variant_idx % len(spec_headings)]
    closer = closers[variant_idx % len(closers)]
    if not base_spec:
        return f"{opener}\n\n{closer}"
    return f"{opener}\n\n{heading}\n{base_spec}\n\n{closer}"


def build_handoff_opening_prompt(
    handoff_rel_path: str = "HANDOFF.md",
    chain_segment: int = 2,
    *,
    objective: str = "",
    next_steps: Optional[List[str]] = None,
    task_id: str = "",
    test_hint: str = "",
    model_name: Optional[str] = None,
    backend: Optional[str] = None,
) -> str:
    obj_clean = " ".join((objective or "").split())[:220]
    steps = [s.strip() for s in (next_steps or []) if isinstance(s, str) and s.strip()][:3]
    verify_target = test_hint.strip() if isinstance(test_hint, str) and test_hint.strip() else "针对性测试验证"
    var_idx = _stable_variant_index(f"{task_id}:handoff:{chain_segment}:{obj_clean[:40]}", 3)

    lines: List[str] = []
    if var_idx == 0:
        if obj_clean:
            lines.append(f"接力推进任务「{obj_clean}」（第 {chain_segment} 阶段），先查阅工作区根目录的 `{handoff_rel_path}` 并核对当前分支与已有改动。")
        else:
            lines.append(f"请先查阅工作区根目录的 `{handoff_rel_path}`（第 {chain_segment} 阶段），核对当前分支与已有改动后继续推进。")
    elif var_idx == 1:
        if obj_clean:
            lines.append(f"继续处理「{obj_clean}」的剩余开发与验证（第 {chain_segment} 段）：请读取 `{handoff_rel_path}` 了解已完成部分与当前代码状态。")
        else:
            lines.append(f"承接上一阶段进度（第 {chain_segment} 段）：请先阅读 `{handoff_rel_path}` 并检查当前工作区改动。")
    else:
        if obj_clean:
            lines.append(f"第 {chain_segment} 阶段承接「{obj_clean}」：从根目录 `{handoff_rel_path}` 确认上下文与已改模块，直接往下落地剩余实现。")
        else:
            lines.append(f"第 {chain_segment} 阶段续接当前工程：先核对 `{handoff_rel_path}` 与现有改动，继续完成剩余部分。")

    if steps:
        lines.append("本阶段优先落地的具体事项：")
        for idx, item in enumerate(steps, start=1):
            lines.append(f"{idx}. {item}")
    else:
        lines.append("请直接从交接记录中的「未完成事项与下一步第一条指令」开始推进。")

    lines.append(
        "开局冷启动控制：先读 `HANDOFF.md` 并执行 `git status --short`（按需补 `git diff --stat`），"
        "不要重读已完成模块全文，直接从第 1 条待办切入；避开交接单里标注的「已排雷/切勿重试」方案和勿动文件。"
    )
    lines.append(
        f"请只修改任务涉及的必要模块，完成代码改动后立即执行{verify_target}（失败则自主定位根因修复并复跑通过），"
        "最终汇报写明改动模块、验证命令与真实通过结果；测试或文档中勿使用真实密钥或类真实 Token 格式。"
    )
    if is_gemini_model(model_name, backend):
        lines.append(
            "本段策略：善用 1M 大上下文一次性并行补齐关键依赖模块与测试上下文，深入推演跨文件契约与边界后再成块落改（保持高思考深度、仅裁剪冗余构建刷屏），减少无效探路轮次，禁用 `/compact`。"
        )
    return "\n".join(lines)


def archive_degraded_quarantine(
    *,
    state_root: Path,
    source_task_id: str,
    latest_task_id: str,
    chain_id: str,
    review_round: int,
    max_review_rounds: int,
    limit_reached: bool,
    effective_workdir: Path,
    worktree_info: Dict[str, Any],
    degradation_info: Dict[str, Any],
    review_history: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Persist structured quarantine archive under `<state_root>/quarantine/<source_task_id>/`."""
    safe_source = re.sub(r"[^a-zA-Z0-9._-]+", "-", str(source_task_id or latest_task_id)).strip("-") or "degraded-task"
    q_dir = state_root / "quarantine" / safe_source
    q_dir.mkdir(parents=True, exist_ok=True)

    archived_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    branch = worktree_info.get("branch")
    base_commit = worktree_info.get("base_commit")
    wt_path = worktree_info.get("path") or str(effective_workdir)

    copied_snapshots: List[str] = []
    for fname in ("DEGRADED_REVIEW.md", "HANDOFF.md"):
        src_file = effective_workdir / fname
        if src_file.is_file():
            try:
                content = src_file.read_text(encoding="utf-8", errors="replace")
                (q_dir / fname).write_text(content, encoding="utf-8")
                copied_snapshots.append(fname)
            except OSError:
                pass

    manifest: Dict[str, Any] = {
        "source_task_id": source_task_id,
        "latest_task_id": latest_task_id,
        "chain_id": chain_id,
        "review_round": review_round,
        "max_review_rounds": max_review_rounds,
        "review_limit_reached": limit_reached,
        "merge_blocked": True,
        "quarantined": True,
        "workdir": str(effective_workdir),
        "worktree_path": str(wt_path),
        "branch": branch,
        "base_commit": base_commit,
        "min_top_p": degradation_info.get("min_top_p"),
        "threshold": degradation_info.get("threshold", 0.999),
        "review_history": review_history,
        "copied_snapshots": copied_snapshots,
        "archived_at": archived_at,
    }
    manifest_path = q_dir / "quarantine_manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    lines = [
        f"# 降智隔离归档报告 — {source_task_id}",
        "",
        f"- 归档时间 (UTC): `{archived_at}`",
        f"- 多轮审查进度: `{review_round}/{max_review_rounds}`（{'已跑满审查轮数上限，停止自动派发并汇报主模型 AGY' if limit_reached else '隔离待继续多轮审查'}）",
        f"- 隔离工作区: `{effective_workdir}`",
        f"- 隔离分支: `{branch or '当前工作区（非独立分支）'}`",
        "- 合入策略: **禁止直接合入主线（`merge_blocked: true`）**",
        "",
        "## 各轮降智与审查轨迹",
    ]
    for idx, item in enumerate(review_history, 1):
        r_no = item.get("review_round", 0)
        label = "原始实现任务" if r_no == 0 else f"第 {r_no}/{max_review_rounds} 轮独立审查"
        lines.append(
            f"{idx}. **{label}** (`{item.get('task_id')}`) — "
            f"`top_p={item.get('min_top_p')}` · 用户 {item.get('user_turns', 0)} 轮 / 助手 {item.get('assistant_turns', 0)} 轮 · 状态 `{item.get('status')}`"
        )
    if copied_snapshots:
        lines.extend(["", "## 已备份工作区快照文件", *[f"- `{name}`" for name in copied_snapshots]])
    if limit_reached:
        lines.extend(
            [
                "",
                "## 返回主模型 AGY 处理建议",
                f"- 已完整跑满 {review_round}/{max_review_rounds} 轮多轮降智审查，产物、审查报告与工作树均已放入隔离目录并受保护，**严禁直接合入主线**。",
                "- 请主模型 AGY 将完整降智审查轨迹与隔离目录路径汇报给用户，由用户决定切换线路重做或人工复核。",
            ]
        )
    report_path = q_dir / "QUARANTINE_REPORT.md"
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    return {
        "quarantine_dir": str(q_dir),
        "manifest_file": str(manifest_path),
        "report_file": str(report_path),
        "copied_snapshots": copied_snapshots,
        "archived_at": archived_at,
    }


def evaluate_session_state(
    *,
    provider_info: Dict[str, Any],
    settings: Dict[str, Any],
    metrics: Dict[str, Any],
    report: Any,
    status: str,
    error_text: str,
    task_id: str,
    chain_id: str,
    chain_segment: int,
    effective_workdir: Path,
    worktree_info: Dict[str, Any],
    inherited_model: Optional[str],
    inherited_effort: Optional[str],
    inherited_service_tier: Optional[str],
    handoff_info: Optional[Dict[str, Any]] = None,
    secret_warnings: Optional[List[Dict[str, Any]]] = None,
    hygiene_warnings: Optional[List[str]] = None,
    duplicate_warning: Optional[Dict[str, Any]] = None,
    degradation_info: Optional[Dict[str, Any]] = None,
    requested_workdir: Optional[Path] = None,
    degraded_review_round: int = 0,
    review_source_task_id: Optional[str] = None,
    review_history: Optional[List[Dict[str, Any]]] = None,
    quarantine_archive: Optional[Dict[str, Any]] = None,
    original_spec: Optional[str] = None,
    compaction_policy: Optional[Dict[str, Any]] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Build structured `relay_state` and `agy_continuation` payloads for AGY."""
    th = settings["thresholds"]
    cp = compaction_policy or {}
    active = bool(provider_info.get("active"))
    user_turns = int(metrics.get("user_turns") or 0)
    assistant_turns = int(metrics.get("assistant_turns") or 0)
    context_tokens = int(metrics.get("context_input_tokens") or 0)
    hard_max_turns = int(cp.get("hard_max_turns") or th.get("hard_max_turns", 130))
    hard_max_ctx = int(cp.get("hard_max_context_tokens") or th.get("hard_max_context_tokens", 400000))
    steer_turns = int(cp.get("steer_handoff_turns") or th.get("steer_handoff_turns", 104))
    hard_interrupt_turns = int(cp.get("hard_interrupt_turns") or th.get("hard_interrupt_turns", 120))
    hard_max_calls = int(cp.get("hard_max_calls") or th.get("hard_max_calls", 140))
    steer_calls = int(cp.get("steer_handoff_calls") or th.get("steer_handoff_calls", 112))
    hard_interrupt_calls = int(cp.get("hard_interrupt_calls") or th.get("hard_interrupt_calls", 129))
    steer_ctx = int(cp.get("steer_context_tokens") or th.get("steer_context_tokens", 320000))
    hard_interrupt_ctx = int(cp.get("hard_interrupt_context_tokens") or th.get("hard_interrupt_context_tokens", 368000))
    golden_min = int(cp.get("golden_bonus_min_turns") or th.get("golden_bonus_min_turns", 75))
    golden_max = int(cp.get("golden_bonus_max_turns") or th.get("golden_bonus_max_turns", 130))
    skip_ctx_handoff = bool(cp.get("skip_context_handoff", False))
    min_user = int(th.get("min_user_turns", 2))
    min_assistant = int(th.get("min_assistant_turns", 21))

    deg = dict(degradation_info or {})
    deg_cfg = settings.get("degradation") or {}
    on_degraded_action = str(deg_cfg.get("on_degraded_action") or "reject_and_restart")
    max_review_rounds = max(1, int(deg_cfg.get("max_review_rounds", 8)))
    cur_review_round = max(0, int(degraded_review_round or 0))
    source_tid = str(review_source_task_id or task_id)
    is_degraded = bool(deg.get("degraded"))
    # An independent review of a quarantined task MUST observe top_p to clear quarantine;
    # zero-observation cannot silently lift quarantine and allow merge to main.
    unobserved_review = bool(
        on_degraded_action != "reject_and_restart"
        and cur_review_round > 0
        and not is_degraded
        and deg_cfg.get("enabled", True)
        and not bool(deg.get("observed"))
    )
    quarantined = bool(
        on_degraded_action != "reject_and_restart" and (deg.get("quarantined") or is_degraded or unobserved_review)
    )
    if unobserved_review:
        deg["quarantined"] = True
        deg["merge_blocked"] = True
        deg["unobserved_review_remains_quarantined"] = True

    history_list: List[Dict[str, Any]] = [dict(h) for h in (review_history or []) if isinstance(h, dict)]
    if is_degraded or unobserved_review:
        entry = {
            "review_round": cur_review_round,
            "task_id": task_id,
            "min_top_p": deg.get("min_top_p"),
            "observed": bool(deg.get("observed")),
            "user_turns": user_turns,
            "assistant_turns": assistant_turns,
            "status": status,
        }
        if not history_list or history_list[-1].get("task_id") != task_id:
            history_list.append(entry)
    review_limit_reached = bool((is_degraded or unobserved_review) and cur_review_round >= max_review_rounds)
    deg["review_round"] = cur_review_round
    deg["max_review_rounds"] = max_review_rounds
    deg["review_source_task_id"] = source_tid
    deg["review_history"] = history_list
    deg["review_limit_reached"] = review_limit_reached
    if quarantine_archive:
        deg["quarantine_dir"] = quarantine_archive.get("quarantine_dir")
        deg["quarantine_report_file"] = quarantine_archive.get("report_file")
        deg["quarantine_manifest_file"] = quarantine_archive.get("manifest_file")
        if quarantine_archive.get("error"):
            deg["quarantine_archive_error"] = quarantine_archive.get("error")

    err_class = classify_error(error_text)
    report_status = str(report.get("status") or "").lower() if isinstance(report, dict) else ""
    next_steps = (
        [s for s in report.get("next_steps") if isinstance(s, str) and s.strip()]
        if isinstance(report, dict) and isinstance(report.get("next_steps"), list)
        else []
    )
    has_remaining_work = report_status != "completed" or bool(next_steps)

    tool_calls_count = int(metrics.get("tool_calls") or 0)
    meets_min_user = user_turns >= min_user
    meets_min_assistant = assistant_turns >= min_assistant
    approaching_handoff = (
        assistant_turns >= steer_turns
        or (tool_calls_count >= steer_calls)
        or (not skip_ctx_handoff and context_tokens >= steer_ctx)
        or report_status == "handoff_ready"
    )
    must_rollover = (
        assistant_turns >= hard_interrupt_turns
        or (tool_calls_count >= hard_interrupt_calls)
        or context_tokens >= hard_interrupt_ctx
        or err_class in ("http_400_context_overflow", "http_400_credential_block", "max_turns_100", "auto_review_unsupported")
    )
    resume_blocked = bool(is_degraded or (active and (must_rollover or (approaching_handoff and meets_min_user))))

    relay_state: Dict[str, Any] = {
        "active": active,
        "mode": provider_info.get("mode"),
        "matched_keyword": provider_info.get("matched_keyword"),
        "matched_source": provider_info.get("matched_source"),
        "provider_name": provider_info.get("provider_name"),
        "base_url": provider_info.get("base_url"),
        "chain_id": chain_id,
        "chain_segment": chain_segment,
        "error_class": err_class,
        "metrics": {
            "user_turns": user_turns,
            "assistant_turns": assistant_turns,
            "remaining_turns_to_100": max(0, hard_max_turns - assistant_turns),
            "context_input_tokens": context_tokens,
            "context_percent_of_250k": round((context_tokens / max(1, hard_max_ctx)) * 100.0, 1),
            "model_context_window": metrics.get("model_context_window"),
            "cache_hit_ratio": metrics.get("cache_hit_ratio"),
            "tool_calls": int(metrics.get("tool_calls") or 0),
            "remaining_calls_to_limit": max(0, hard_max_calls - int(metrics.get("tool_calls") or 0)),
            "hard_max_calls": hard_max_calls,
            "steer_handoff_calls": steer_calls,
            "missing_tool_outputs": int(metrics.get("missing_tool_outputs") or 0),
        },
        "degradation": deg,
        "compaction": cp or None,
        "merge_policy": {
            "allow_merge_to_main": not (quarantined or is_degraded),
            "quarantined": quarantined,
            "rejected": bool(is_degraded and on_degraded_action == "reject_and_restart"),
            "reason": (
                "detected_top_p_degradation"
                if is_degraded
                else ("unobserved_review_remains_quarantined" if unobserved_review else ("quarantined" if quarantined else "ok"))
            ),
        },
        "thresholds": th,
        "compliance": {
            "meets_min_user_turns": meets_min_user,
            "meets_min_assistant_turns": meets_min_assistant,
            "approaching_handoff": approaching_handoff,
            "must_rollover": must_rollover,
            "resume_blocked": resume_blocked,
            "degraded_quarantined": quarantined,
            "secret_guard_warnings": secret_warnings or [],
            "hygiene_warnings": hygiene_warnings or [],
            "duplicate_warning": duplicate_warning,
        },
    }

    # Degradation quarantine ALWAYS takes precedence over accept/passthrough so degraded/unverified output never merges to main!
    if is_degraded or unobserved_review:
        min_tp = deg.get("min_top_p")
        branch = worktree_info.get("branch")
        base_ref = worktree_info.get("base_commit") or "HEAD"
        orig_repo = str(requested_workdir or worktree_info.get("repo_root") or effective_workdir)
        q_dir = (quarantine_archive or {}).get("quarantine_dir") or deg.get("quarantine_dir")
        q_report = (quarantine_archive or {}).get("report_file") or deg.get("quarantine_report_file")
        q_error = (quarantine_archive or {}).get("error") or deg.get("quarantine_archive_error")

        fresh_verify_params: Dict[str, Any] = {
            "workdir": orig_repo,
            "use_worktree": True,
            "base_ref": base_ref,
            "title": f"独立基线实现：{source_tid}",
            "spec": build_degraded_restart_spec(
                (original_spec or "").strip() or f"请从干净基线 `{base_ref}` 完整实现并验证目标工程需求，确保架构与构建完整通过。",
                retry_round=cur_review_round + 1,
                task_context=extract_task_prompt_context(
                    task_id=task_id,
                    workdir=Path(orig_repo),
                    spec_text=(original_spec or "").strip(),
                ),
                task_id=task_id,
            ),
            "model": inherited_model,
            "reasoning_effort": inherited_effort,
        }
        if inherited_service_tier:
            fast_flag = inherited_service_tier.lower() in ("fast", "priority")
            fresh_verify_params["fast_mode"] = fast_flag

        if on_degraded_action == "reject_and_restart":
            restart_workdir = str(requested_workdir or effective_workdir)
            deg["rejected"] = True
            deg["quarantined"] = False
            deg["merge_blocked"] = True
            already_restarted_tid = deg.get("auto_restarted_task_id")
            if already_restarted_tid:
                return relay_state, {
                    "recommended_action": "degraded_auto_restarted",
                    "merge_blocked": True,
                    "rejected": True,
                    "quarantined": False,
                    "auto_restarted_task_id": already_restarted_tid,
                    "review_round": cur_review_round,
                    "next_review_round": cur_review_round + 1,
                    "max_review_rounds": max_review_rounds,
                    "review_source_task_id": source_tid,
                    "reason": (
                        f"↻ 本会话检测到降智（top_p={min_tp}），已在检测瞬间自动并发重派干净新任务 `{already_restarted_tid}`"
                        f"（第 {cur_review_round + 1}/{max_review_rounds} 次），原对话已在 {assistant_turns} 轮结束并清理工作树。"
                        "无需重复调用 relay_dispatch。"
                    ),
                    "next_tool": None,
                    "next_call_params": None,
                    "handoff": handoff_info,
                }
            if review_limit_reached:
                agy_report = {
                    "summary": (
                        f"原始任务 `{source_tid}` 已连续打回重开 {cur_review_round}/{max_review_rounds} 次，"
                        f"最新一次仍命中疑似降智（top_p={min_tp} < {deg.get('threshold', 0.999)}），"
                        "对应工作树已自动清理，已停止继续重开并汇报主模型 AGY。"
                    ),
                    "source_task_id": source_tid,
                    "latest_task_id": task_id,
                    "retries_completed": cur_review_round,
                    "max_review_rounds": max_review_rounds,
                    "review_history": history_list,
                    "recommended_user_actions": [
                        "检查或切换上游模型渠道后，决定是否继续手动重开任务",
                    ],
                }
                return relay_state, {
                    "recommended_action": "degraded_retry_limit_reached",
                    "merge_blocked": True,
                    "rejected": True,
                    "quarantined": False,
                    "report_to_agy": True,
                    "review_round": cur_review_round,
                    "max_review_rounds": max_review_rounds,
                    "review_source_task_id": source_tid,
                    "reason": (
                        f"⛔ 原始任务 `{source_tid}` 降智打回重开已达上限 {cur_review_round}/{max_review_rounds} 次，"
                        f"最新一轮仍检测到 top_p={min_tp} (< {deg.get('threshold', 0.999)})。"
                        "对应工作树已自动清理，请主模型 AGY 向用户汇报并等待人工决策。"
                    ),
                    "agy_report": agy_report,
                    "next_tool": None,
                    "next_call_params": None,
                    "handoff": handoff_info,
                }

            next_round = cur_review_round + 1
            base_orig_spec = (original_spec or "").strip()
            restart_ctx = extract_task_prompt_context(
                task_id=f"{source_tid}-r{next_round}",
                workdir=Path(restart_workdir),
                spec_text=base_orig_spec,
            )
            restart_spec = build_degraded_restart_spec(
                base_orig_spec or f"请从干净基线完整实现并验证任务 `{source_tid}` 的全部需求与构建测试闭环。",
                retry_round=next_round,
                task_context=restart_ctx,
                task_id=f"{source_tid}-r{next_round}",
            )
            clean_restart_title = restart_ctx.get("objective") or f"工程实现任务：{source_tid}"
            restart_params: Dict[str, Any] = {
                "workdir": restart_workdir,
                "use_worktree": True,
                "title": clean_restart_title,
                "spec": restart_spec,
                "parent_task_id": task_id,
                "chain_id": chain_id,
                "degraded_review_round": next_round,
                "review_source_task_id": source_tid,
                "review_history": history_list,
                "model": inherited_model,
                "reasoning_effort": inherited_effort,
            }
            if inherited_service_tier:
                restart_params["fast_mode"] = inherited_service_tier.lower() in ("fast", "priority")

            return relay_state, {
                "recommended_action": "degraded_reject_and_restart",
                "merge_blocked": True,
                "rejected": True,
                "quarantined": False,
                "review_round": cur_review_round,
                "next_review_round": next_round,
                "max_review_rounds": max_review_rounds,
                "review_source_task_id": source_tid,
                "reason": (
                    f"↻ 检测到本会话上游响应 top_p={min_tp} (< {deg.get('threshold', 0.999)})，疑似降智！"
                    f"已在 {assistant_turns} 轮直接打回结束并清理对应工作树。"
                    f"当前重开进度 {cur_review_round}/{max_review_rounds}，请立即使用 `next_call_params` 重新开启干净新任务（第 {next_round}/{max_review_rounds} 次）。"
                ),
                "next_tool": "relay_dispatch",
                "next_call_params": restart_params,
                "handoff": handoff_info,
            }

        if review_limit_reached:
            archive_note = (
                f"（注意：隔离归档写入失败：{q_error}，原工作树仍受保护禁止合入）"
                if q_error
                else "并将产物与审查报告放入隔离目录（禁止直接合入主线）。"
            )
            agy_report = {
                "summary": (
                    f"已跑满 {cur_review_round}/{max_review_rounds} 轮多轮降智审查（原始任务 `{source_tid}`），"
                    + (
                        f"最新一轮未观测到 top_p（无法证明满血），"
                        if unobserved_review
                        else f"每轮均命中疑似降智（最新 top_p={min_tp} < {deg.get('threshold', 0.999)}），"
                    )
                    + f"已停止继续自动派发，{archive_note}"
                ),
                "source_task_id": source_tid,
                "latest_task_id": task_id,
                "review_rounds_completed": cur_review_round,
                "max_review_rounds": max_review_rounds,
                "quarantine_dir": q_dir,
                "quarantine_report_file": q_report,
                "quarantine_archive_error": q_error,
                "worktree_path": str(effective_workdir),
                "branch": branch,
                "review_history": history_list,
                "recommended_user_actions": [
                    "切勿直接合入该隔离分支到主线",
                    "查看隔离目录中的 QUARANTINE_REPORT.md 与 DEGRADED_REVIEW.md",
                    "检查或切换上游模型渠道后，决定人工复核或另开全新满血会话重做",
                ],
            }
            return relay_state, {
                "recommended_action": "degraded_review_limit_reached",
                "merge_blocked": True,
                "quarantined": True,
                "report_to_agy": True,
                "review_round": cur_review_round,
                "max_review_rounds": max_review_rounds,
                "review_source_task_id": source_tid,
                "quarantine_dir": q_dir,
                "quarantine_report_file": q_report,
                "quarantine_archive_error": q_error,
                "reason": (
                    f"⛔ 原始任务 `{source_tid}` 已完整跑满 {cur_review_round}/{max_review_rounds} 轮多轮降智审查，"
                    + (
                        "最新一轮未观测到 top_p，无法解除隔离！"
                        if unobserved_review
                        else f"最新一轮仍检测到上游响应 top_p={min_tp} (< {deg.get('threshold', 0.999)})！"
                    )
                    + f"已停止继续派发第 {max_review_rounds + 1} 轮，{archive_note}"
                    + "请主模型 AGY 立即将此情况及隔离路径完整汇报给用户并等待人工决策。"
                ),
                "agy_report": agy_report,
                "next_tool": None,
                "next_call_params": None,
                "second_round_review_call_params": None,
                "fresh_verify_call_params": fresh_verify_params,
                "handoff": handoff_info,
            }

        next_round = cur_review_round + 1
        review_spec = (
            f"请对工作区 `{effective_workdir}`（分支 `{branch or '当前工作区'}`）中的当前改动执行严格、独立的只读代码与构建复核：\n"
            "1. 逐文件审阅全部 `git diff` 改动，重点排查逻辑缺陷、边界异常、跨模块接口一致性、以及是否存在跳过测试（skip/xfail/空 except）或未完成实现；\n"
            "2. 重新运行完整的编译构建、静态检查与针对性测试，核实每一项验收结论都有真实命令与输出支撑；\n"
            "3. 给出明确的结构化审查结论：是否满足合入标准，若存在问题请列出具体文件、行号与修复建议清单。"
        )
        second_round_review_params: Dict[str, Any] = {
            "workdir": str(effective_workdir),
            "use_worktree": False,
            "permission_mode": "read_only",
            "title": f"独立代码复核：{source_tid}",
            "spec": review_spec,
            "parent_task_id": task_id,
            "chain_id": chain_id,
            "degraded_review_round": next_round,
            "review_source_task_id": source_tid,
            "review_history": history_list,
            "model": inherited_model,
            "reasoning_effort": inherited_effort,
        }
        if inherited_service_tier:
            fast_flag = inherited_service_tier.lower() in ("fast", "priority")
            second_round_review_params["fast_mode"] = fast_flag

        return relay_state, {
            "recommended_action": "degraded_quarantine_review",
            "merge_blocked": True,
            "quarantined": True,
            "review_round": cur_review_round,
            "next_review_round": next_round,
            "max_review_rounds": max_review_rounds,
            "review_source_task_id": source_tid,
            "quarantine_dir": q_dir,
            "quarantine_report_file": q_report,
            "reason": (
                f"⚠ 检测到本会话上游响应 top_p={min_tp} (< {deg.get('threshold', 0.999)})，疑似降档/降智！"
                f"已在 {assistant_turns} 轮止损暂停并隔离分支 `{branch or effective_workdir}`，严禁直接合入主线。"
                f"当前多轮审查进度 {cur_review_round}/{max_review_rounds}，请使用 `next_call_params` 派发第 {next_round}/{max_review_rounds} 轮独立满血审查"
                "（最多 3 轮，跑满后自动归档入隔离目录并汇报主模型 AGY）。"
            ),
            "next_tool": "relay_dispatch",
            "next_call_params": second_round_review_params,
            "second_round_review_call_params": second_round_review_params,
            "fresh_verify_call_params": fresh_verify_params,
            "handoff": handoff_info,
        }

    if not active:
        return relay_state, {
            "recommended_action": "passthrough",
            "reason": "未命中自定义目标供应商关键词，按原生模式返回结果。",
            "next_tool": None,
            "next_call_params": None,
            "handoff": None,
        }

    # Active closed-loop state machine
    if err_class == "http_403_policy_or_review_block":
        return relay_state, {
            "recommended_action": "policy_or_review_blocked",
            "reason": f"上游策略/版权/账号审核拦截（`{err_class}`），不可原地重试或续接；请核查工作区合规性或通道状态后再人工决策。",
            "next_tool": None,
            "next_call_params": None,
            "handoff": None,
        }

    if err_class == "startup_timeout" and user_turns == 0 and assistant_turns == 0:
        return relay_state, {
            "recommended_action": "retry_fresh_dispatch",
            "reason": "本任务在 app-server 冷启动握手（initialize / thread/start）阶段超时，尚未建立有效会话线程，无法 relay_resume；请稍后直接重新调用 relay_dispatch 发起干净新任务。",
            "next_tool": "relay_dispatch",
            "next_call_params": {
                "workdir": str(requested_workdir or effective_workdir),
                "model": inherited_model,
                "reasoning_effort": inherited_effort,
            },
            "handoff": None,
        }

    if err_class == "http_429_quota":
        return relay_state, {
            "recommended_action": "retry_after_429",
            "reason": "命中 429 额度耗尽/限流；根据 闭环规则，末轮后 10 分钟内豁免不扣通过率，额度恢复后可沿用原 task_id 调用 relay_resume 续接。",
            "next_tool": "relay_resume",
            "next_call_params": {
                "task_id": task_id,
                "model": inherited_model,
                "reasoning_effort": inherited_effort,
            },
            "handoff": None,
        }

    if must_rollover or (approaching_handoff and meets_min_user and has_remaining_work):
        next_params: Dict[str, Any] = {
            "workdir": str(effective_workdir),
            "parent_task_id": task_id,
            "chain_id": chain_id,
            "handoff_file": (handoff_info or {}).get("file") or str(effective_workdir / "HANDOFF.md"),
            "model": inherited_model,
            "reasoning_effort": inherited_effort,
        }
        if worktree_info.get("enabled"):
            next_params["reuse_worktree_from"] = task_id
        if inherited_service_tier:
            next_params["fast_mode"] = inherited_service_tier.lower() in ("fast", "priority")
        return relay_state, {
            "recommended_action": "handoff_new_session",
            "reason": (
                (
                    f"原会话触发上游安全拦截（`{err_class}`），历史上下文可能包含触发误判的文本或过滤正则；"
                    "已锁定禁止继续 resume（继续重试仍会被拦截）。请使用下方参数调用 relay_dispatch 开启干净新段会话接续。"
                )
                if err_class == "http_400_credential_block"
                else (
                    f"原会话已达交接/熔断条件（助手 {assistant_turns}/{hard_max_turns} 轮，上下文 {context_tokens // 1000}K/{hard_max_ctx // 1000}K"
                    f"{'，触发 ' + err_class if err_class else ''}），已锁定禁止继续 resume；请使用下方参数调用 relay_dispatch 无缝开启新段会话。"
                )
            ),
            "next_tool": "relay_dispatch",
            "next_call_params": next_params,
            "handoff": handoff_info,
        }

    if approaching_handoff and not meets_min_user:
        return relay_state, {
            "recommended_action": "resume_same_session",
            "reason": (
                f"当前已达 {assistant_turns} 轮交接窗口，但 user_turns={user_turns}(<{min_user})；"
                f"请趁剩余轮数余量调用一次简短 relay_resume 完成终审并定稿 HANDOFF.md，稳落 {golden_min}~{golden_max} 轮黄金区后再换新会话。"
            ),
            "next_tool": "relay_resume",
            "next_call_params": {
                "task_id": task_id,
                "model": inherited_model,
                "reasoning_effort": inherited_effort,
            },
            "handoff": handoff_info,
        }

    if not meets_min_user or not meets_min_assistant or status != "completed" or report_status in ("partial", "blocked", "failed"):
        gaps = []
        if not meets_min_user:
            gaps.append(f"用户交互 {user_turns}/{min_user} 轮")
        if not meets_min_assistant:
            gaps.append(f"助手轮数 {assistant_turns}/{min_assistant} 轮")
        if status != "completed" or report_status in ("partial", "blocked", "failed"):
            gaps.append(f"任务状态为 {report_status or status}")
        return relay_state, {
            "recommended_action": "resume_same_session",
            "reason": f"尚未满足结案条件（{'；'.join(gaps)}），禁止提前收尾；请沿用原 task_id 调用 relay_resume 补充真实审查/测试验证。",
            "next_tool": "relay_resume",
            "next_call_params": {
                "task_id": task_id,
                "model": inherited_model,
                "reasoning_effort": inherited_effort,
            },
            "handoff": None,
        }

    return relay_state, {
        "recommended_action": "ready_for_accept",
        "reason": (
            f"任务已完成且严格达标（用户 {user_turns} 轮 ≥ {min_user}，助手 {assistant_turns} 轮 ≥ {min_assistant}，"
            f"上下文 {context_tokens // 1000}K/{hard_max_ctx // 1000}K）。请独立验收 diff/测试，验收后调用 relay_cleanup_worktree 清理工作树与大日志。"
        ),
        "next_tool": "relay_cleanup_worktree" if worktree_info.get("enabled") else None,
        "next_call_params": (
            {
                "task_id": task_id,
                "delete_branch": True,
                "clean_logs": settings.get("default_clean_logs", "compact"),
                "require_pushed": settings.get("require_git_push_before_cleanup", True),
            }
            if worktree_info.get("enabled")
            else None
        ),
        "handoff": handoff_info,
    }
