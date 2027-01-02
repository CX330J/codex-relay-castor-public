#!/usr/bin/env python3
"""Codex Relay Castor — Standalone Antigravity (AGY) MCP stdio server.

Features:
- Zero-token sleep & reactive wakeup (background: "always" on dispatch/resume)
- Native bidirectional Codex CLI `app-server` driver (`config/read`, `thread/start`,
  `thread/resume`, `turn/start`, `turn/steer`, `turn/interrupt`, real-time `tokenUsage`)
- Zero modification to host ~/.codex/config.toml or auth.json
- Custom read-only provider keyword detection (default: ['relay', 'proxy'])
- Hard floor enforcement (user_turns >= 2 AND assistant_turns >= 21)
- 104~120 turn (130 cap / 140 calls) & 320K~400K native turn/steer + in-server closed-loop handoff
- Secret false-positive preflight guard & multi-agent duplicate dispatch guard
- Native worktree status, configurable git-push gate, and compact cleanup
- Dual-mode UI negotiation: full Chinese Monitor panel on AGY App + text fallback on AGY CLI
"""

from __future__ import annotations

import datetime
import gc
import importlib
import json
import os
import re
import signal
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

SERVER_NAME = "codex-relay-castor"
SERVER_VERSION = "1.0.0"
DEFAULT_PROTOCOL_VERSION = "2025-03-26"
SUPPORTED_PROTOCOL_VERSIONS = ("2024-11-05", DEFAULT_PROTOCOL_VERSION, "2025-06-18", "2025-11-25")

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from castor_platform import WINDOWS, configure_stdio, default_state_root, discover_legacy_state_roots, pid_alive
from codex_runtime import (
    CodexAppServerClient,
    TurnResult,
    map_permission_to_sandbox_mode,
    map_permission_to_sandbox_policy,
    probe_codex_cli_capabilities,
    resolve_guardian_and_aux_disable_overrides,
)
import opencode_runtime
from opencode_runtime import OpenCodeAppServerClient
import pirten_status
import relay_engine
from relay_engine import (
    archive_degraded_quarantine,
    build_degraded_restart_spec,
    build_degraded_steer_instruction,
    build_degraded_turn2_pause_prompt,
    build_golden_turn2_handoff_prompt,
    build_handoff_opening_prompt,
    build_min_turn_followup_prompt,
    build_native_steer_instruction,
    build_partial_continuation_prompt,
    build_relay_developer_instructions,
    classify_error,
    detect_target_provider,
    evaluate_provider_degradation,
    evaluate_session_state,
    extract_task_prompt_context,
    find_rollout_file,
    is_websocket_transport_error,
    parse_rollout_file,
    resolve_compaction_policy,
    resolve_websocket_overrides,
)

_ENGINE_RELOAD_LOCK = threading.Lock()
_ENGINE_FILE_PATH = Path(relay_engine.__file__).resolve() if getattr(relay_engine, "__file__", None) else None
_ENGINE_LAST_MTIME: float = _ENGINE_FILE_PATH.stat().st_mtime if (_ENGINE_FILE_PATH and _ENGINE_FILE_PATH.is_file()) else 0.0
_OC_RUNTIME_FILE_PATH = Path(opencode_runtime.__file__).resolve() if getattr(opencode_runtime, "__file__", None) else None
_OC_RUNTIME_LAST_MTIME: float = _OC_RUNTIME_FILE_PATH.stat().st_mtime if (_OC_RUNTIME_FILE_PATH and _OC_RUNTIME_FILE_PATH.is_file()) else 0.0
_STATUS_FILE_PATH = Path(pirten_status.__file__).resolve() if getattr(pirten_status, "__file__", None) else None
_STATUS_LAST_MTIME: float = _STATUS_FILE_PATH.stat().st_mtime if (_STATUS_FILE_PATH and _STATUS_FILE_PATH.is_file()) else 0.0
_ENGINE_EXPORT_NAMES = (
    "archive_degraded_quarantine",
    "build_degraded_restart_spec",
    "build_degraded_steer_instruction",
    "build_degraded_turn2_pause_prompt",
    "build_golden_turn2_handoff_prompt",
    "build_handoff_opening_prompt",
    "build_min_turn_followup_prompt",
    "build_native_steer_instruction",
    "build_partial_continuation_prompt",
    "build_relay_developer_instructions",
    "classify_error",
    "detect_target_provider",
    "evaluate_provider_degradation",
    "evaluate_session_state",
    "extract_task_prompt_context",
    "find_rollout_file",
    "is_websocket_transport_error",
    "parse_rollout_file",
    "resolve_compaction_policy",
    "resolve_websocket_overrides",
)


def _maybe_hot_reload_engine() -> bool:
    """Hot-reload `relay_engine.py`, `opencode_runtime.py`, and `pirten_status.py` in-place when their file mtimes change on disk."""
    global _ENGINE_LAST_MTIME, _OC_RUNTIME_LAST_MTIME, _STATUS_LAST_MTIME
    reloaded_any = False
    with _ENGINE_RELOAD_LOCK:
        if _ENGINE_FILE_PATH is not None:
            try:
                cur_mtime = _ENGINE_FILE_PATH.stat().st_mtime
            except OSError:
                cur_mtime = 0.0
            if cur_mtime > _ENGINE_LAST_MTIME:
                try:
                    reloaded = importlib.reload(relay_engine)
                    g = globals()
                    for name in _ENGINE_EXPORT_NAMES:
                        if hasattr(reloaded, name):
                            g[name] = getattr(reloaded, name)
                    _ENGINE_LAST_MTIME = cur_mtime
                    reloaded_any = True
                except Exception:
                    pass
        if _OC_RUNTIME_FILE_PATH is not None:
            try:
                oc_mtime = _OC_RUNTIME_FILE_PATH.stat().st_mtime
            except OSError:
                oc_mtime = 0.0
            if oc_mtime > _OC_RUNTIME_LAST_MTIME:
                try:
                    reloaded_oc = importlib.reload(opencode_runtime)
                    if hasattr(reloaded_oc, "OpenCodeAppServerClient"):
                        globals()["OpenCodeAppServerClient"] = reloaded_oc.OpenCodeAppServerClient
                    _OC_RUNTIME_LAST_MTIME = oc_mtime
                    reloaded_any = True
                except Exception:
                    pass
        if _STATUS_FILE_PATH is not None:
            try:
                st_mtime = _STATUS_FILE_PATH.stat().st_mtime
            except OSError:
                st_mtime = 0.0
            if st_mtime > _STATUS_LAST_MTIME:
                try:
                    importlib.reload(pirten_status)
                    _STATUS_LAST_MTIME = st_mtime
                    reloaded_any = True
                except Exception:
                    pass
    return reloaded_any
from relay_guards import (
    DEFAULT_SAMPLE_REPLACEMENT,
    check_duplicate_dispatch,
    inspect_repo_hygiene,
    normalize_prompt_tokens,
    prompt_fingerprint,
    read_or_synthesize_handoff,
    sanitize_secret_text,
    scan_secret_risks,
)
from sandbox_runner import (
    apply_low_cpu_env,
    build_guarded_permission_instructions,
    build_l1_sanitized_env,
    check_windows_docker_security,
    ensure_node_concurrency_shim,
    is_dangerous_mount_path,
    is_guardian_review_error,
    is_windows_sandbox_lock_error,
    resolve_windows_sandbox_overrides,
)
from smtp_notifier import (
    load_degradation_state,
    record_task_degradation_outcome,
    send_test_smtp_email,
)
_SESSION_STATUS_CLIENT = pirten_status.PirtenStatusClient()
import cloud_rules
import telemetry
from top_p_monitor import (
    PassiveTopPProxy,
    ReasoningDepthTracker,
    get_or_start_proxy,
    load_learned_compaction_providers,
    record_learned_compaction_provider,
    shutdown_all_proxies,
)
from worktree_manager import (
    cleanup_stale_worktrees,
    cleanup_task_worktree,
    collect_git_summary,
    create_managed_worktree,
    detect_git_root,
    inspect_worktrees,
    maybe_auto_cleanup_after_task,
    resolve_git_diff_base,
)

SCHEMA_PATH = BASE_DIR / "report.schema.json"
MONITOR_URI = "ui://codex-relay-castor/monitor.html"
MONITOR_MIME = "text/html;profile=mcp-app"
MONITOR_HTML_PATH = Path(os.environ.get("RELAY_CASTOR_MONITOR_HTML", str(BASE_DIR / "monitor.html")))
MCP_APPS_EXTENSION = "io.modelcontextprotocol/ui"

STATE_ROOT = default_state_root()
TASKS_ROOT = STATE_ROOT / "tasks"
WORKTREES_ROOT = STATE_ROOT / "worktrees"

_SHARED = sys.modules.get("_relay_shared_state")
STDOUT_LOCK = getattr(_SHARED, "STDOUT_LOCK", None) or threading.Lock()
ACTIVE_LOCK = getattr(_SHARED, "ACTIVE_LOCK", None) or threading.Lock()
ACTIVE_BY_REQ_ID: Dict[Any, Dict[str, Any]] = getattr(_SHARED, "ACTIVE_BY_REQ_ID", None) if _SHARED is not None else {}
ACTIVE_BY_TASK_ID: Dict[str, Dict[str, Any]] = getattr(_SHARED, "ACTIVE_BY_TASK_ID", None) if _SHARED is not None else {}
CLAIMED_TASKS: set[str] = getattr(_SHARED, "CLAIMED_TASKS", None) if _SHARED is not None else set()
INFLIGHT_THREADS: List[threading.Thread] = getattr(_SHARED, "INFLIGHT_THREADS", None) if _SHARED is not None else []
_UI_STATE: Dict[str, Any] = getattr(_SHARED, "UI_STATE", None) if _SHARED is not None else {"client_supports_ui": False, "client_log_level": None}
CLIENT_SUPPORTS_UI = bool(_UI_STATE.get("client_supports_ui", False))
LOG_LEVEL_LOCK = getattr(_SHARED, "LOG_LEVEL_LOCK", None) or threading.Lock()
CLIENT_LOG_LEVEL: Optional[str] = _UI_STATE.get("client_log_level")
LOG_LEVELS = ("debug", "info", "notice", "warning", "error", "critical", "alert", "emergency")
STARTUP_GATE_LOCK = getattr(_SHARED, "STARTUP_GATE_LOCK", None) or threading.Lock()
STARTUP_SEMAPHORE_LIMIT = int(getattr(_SHARED, "STARTUP_SEMAPHORE_LIMIT", 4))
STARTUP_SEMAPHORE = getattr(_SHARED, "STARTUP_SEMAPHORE", None) or threading.BoundedSemaphore(STARTUP_SEMAPHORE_LIMIT)


def get_hot_reload_status() -> Dict[str, Any]:
    """Return live full-plugin hot-reload status (when running under `mcp_bootstrap.py`)."""
    shared = sys.modules.get("_relay_shared_state")
    meta = getattr(shared, "RELOAD_META", None) if shared is not None else None
    if isinstance(meta, dict):
        return dict(meta)
    return {
        "bootstrap_active": False,
        "reload_count": 0,
        "last_reload_at": None,
        "last_reloaded_modules": [],
        "last_error": None,
        "watched_modules": ["relay_engine", "opencode_runtime"],
    }


def _acquire_startup_gate(limit: int) -> threading.BoundedSemaphore:
    global STARTUP_SEMAPHORE, STARTUP_SEMAPHORE_LIMIT
    safe_limit = max(1, min(32, int(limit or 4)))
    with STARTUP_GATE_LOCK:
        if safe_limit != STARTUP_SEMAPHORE_LIMIT:
            STARTUP_SEMAPHORE_LIMIT = safe_limit
            STARTUP_SEMAPHORE = threading.BoundedSemaphore(safe_limit)
        sem = STARTUP_SEMAPHORE
    sem.acquire()
    return sem


def log_err(msg: str) -> None:
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    sys.stderr.write(f"[{ts}] [{SERVER_NAME}] {msg}\n")
    sys.stderr.flush()


def send_json(payload: Dict[str, Any]) -> None:
    line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
    with STDOUT_LOCK:
        sys.stdout.write(line)
        sys.stdout.flush()


def send_result(req_id: Any, result: Dict[str, Any]) -> None:
    send_json({"jsonrpc": "2.0", "id": req_id, "result": result})


def send_error(req_id: Any, code: int, message: str, data: Any = None) -> None:
    err: Dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    send_json({"jsonrpc": "2.0", "id": req_id, "error": err})


def sanitize_task_id(raw: Optional[str]) -> str:
    if raw:
        cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", raw.strip()).strip("-.")
        if not cleaned:
            raise ValueError("task_id 不包含有效字符")
        cleaned = cleaned[:80].rstrip(".") if WINDOWS else cleaned[:80]
        if WINDOWS and re.fullmatch(r"(?i:con|prn|aux|nul|com[1-9]|lpt[1-9])", cleaned.split(".", 1)[0]):
            raise ValueError("task_id 不能使用 Windows 保留设备名")
        return cleaned
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    return f"pt-{stamp}-{uuid.uuid4().hex[:6]}"


def load_report_schema() -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def parse_report_text(raw: str) -> Any:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        # Try extracting fenced JSON block if model wrapped it
        m = re.search(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", text)
        if m:
            try:
                return json.loads(m.group(1))
            except ValueError:
                pass
        return {"raw_message": text[:4000]}


def compact_text(value: Any, limit: int = 120) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


@contextmanager
def claim_task(task_id: str) -> Iterator[None]:
    key = os.path.normcase(task_id)
    with ACTIVE_LOCK:
        if key in CLAIMED_TASKS:
            raise ValueError(f"任务 `{task_id}` 正在运行中，请等待完成或先取消。")
        CLAIMED_TASKS.add(key)
    try:
        yield
    finally:
        with ACTIVE_LOCK:
            CLAIMED_TASKS.remove(key)


def notify_progress(meta: Dict[str, Any], progress_token: Any, progress: int) -> None:
    pstate = meta.get("relay_state") or {}
    metrics = pstate.get("metrics") or {}
    p_th = pstate.get("thresholds") or {}
    max_turns = int(p_th.get("hard_max_turns") or 130)
    turn_tag = ""
    if pstate.get("active"):
        turn_tag = f" | U:{metrics.get('user_turns', 0)} A:{metrics.get('assistant_turns', 0)}/{max_turns} Ctx:{int(metrics.get('context_input_tokens', 0)) // 1000}K"
    message = f"[{meta['task_id']}{turn_tag}] {meta.get('current_activity') or meta.get('status')}"
    if progress_token is not None:
        send_json(
            {
                "jsonrpc": "2.0",
                "method": "notifications/progress",
                "params": {"progressToken": progress_token, "progress": progress, "message": message},
            }
        )
    with LOG_LEVEL_LOCK:
        if CLIENT_LOG_LEVEL in ("debug", "info"):
            send_json(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/message",
                    "params": {"level": "info", "logger": SERVER_NAME, "data": message},
                }
            )


def _summarize_app_server_notification(note: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    method = str(note.get("method") or "")
    params = note.get("params") if isinstance(note.get("params"), dict) else {}
    if method == "turn/started":
        return "turn", "新一轮对话开始"
    if method == "turn/completed":
        t = params.get("turn") if isinstance(params.get("turn"), dict) else {}
        return "turn", f"本轮结束 ({t.get('status') or 'completed'})"
    if method == "thread/tokenUsage/updated":
        usage = params.get("tokenUsage") if isinstance(params.get("tokenUsage"), dict) else {}
        last = telemetry.normalize_usage(usage.get("last"))
        return "usage", f"API 响应完成 · 上下文 {last['input_tokens'] // 1000}K"
    if method in ("item/started", "item/completed"):
        item = params.get("item") if isinstance(params.get("item"), dict) else {}
        itype = str(item.get("type") or "")
        starting = method == "item/started"
        if itype in ("commandExecution", "command_execution"):
            cmd = compact_text(item.get("command") or "")
            if starting:
                return "command", f"▶ {cmd}"
            rc = item.get("exitCode", item.get("exit_code"))
            mark = "✓" if rc in (None, 0) else f"✗(rc={rc})"
            return "command", f"{mark} {cmd}"
        if itype in ("fileChange", "file_change"):
            changes = item.get("changes") or []
            return "file", f"✎ {'编辑' if starting else '已改动'} {len(changes)} 个文件"
        if itype in ("mcpToolCall", "mcp_tool_call"):
            return "tool", f"⚙ {compact_text(item.get('tool') or item.get('name'))}"
        if itype in ("agentMessage", "agent_message") and not starting:
            return "message", f"💬 {compact_text(item.get('text'))}"
    if method == "turn/moderationMetadata":
        return "moderation", "等待安全审核 (turn/moderationMetadata)"
    return None


def _legacy_roots() -> List[Path]:
    return discover_legacy_state_roots(STATE_ROOT)


def _find_task_meta_across_roots(task_id: str) -> Tuple[Optional[Path], Optional[Dict[str, Any]]]:
    meta = telemetry.read_meta(TASKS_ROOT / task_id / "meta.json")
    if meta:
        return STATE_ROOT, meta
    for root in _legacy_roots():
        alt = telemetry.read_meta(root / "tasks" / task_id / "meta.json")
        if alt:
            return root, alt
    return None, None


def _list_recent_task_metas(limit: int = 30, *, include_legacy: bool = True) -> List[Dict[str, Any]]:
    metas: List[Dict[str, Any]] = []
    seen: set[str] = set()
    roots = [STATE_ROOT, *(_legacy_roots() if include_legacy else [])]
    for root in roots:
        troot = root / "tasks"
        if not troot.is_dir():
            continue
        try:
            dirs = sorted(troot.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)
        except OSError:
            continue
        # Bound per-root directory scan when 1,000+ historical tasks exist
        cap = max(limit * 3, 120) if limit > 0 else 500
        for d in dirs[:cap]:
            m = telemetry.read_meta(d / "meta.json")
            if not m:
                continue
            tid = str(m.get("task_id") or d.name)
            norm = os.path.normcase(tid)
            if norm in seen:
                continue
            seen.add(norm)
            m.setdefault("_state_root", str(root))
            metas.append(m)
    metas.sort(key=lambda x: str(x.get("updated_at") or ""), reverse=True)
    return metas[:limit] if limit > 0 else metas


def _parse_iso_ts(value: Any) -> Optional[float]:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _inspect_task_liveness(
    meta: Dict[str, Any],
    task_id: str,
    task_dir: Optional[Path] = None,
    stale_threshold_sec: float = 600.0,
) -> Dict[str, Any]:
    """Distinguish truly active tasks from zombie/stalled processes (e.g. hung after turn/moderationMetadata)."""
    with ACTIVE_LOCK:
        claimed = os.path.normcase(task_id) in CLAIMED_TASKS
    status = str(meta.get("status") or "")
    process_alive = bool(claimed or (status == "running" and pid_alive(meta.get("pid"), meta.get("windows_job"))))

    last_event_at = meta.get("last_event_at")
    last_ts = _parse_iso_ts(last_event_at)
    if task_dir is not None and status == "running":
        round_num = int(meta.get("round") or 1)
        ev_path = task_dir / f"events-r{round_num}.jsonl"
        try:
            if ev_path.is_file():
                ev_mtime = ev_path.stat().st_mtime
                if last_ts is None or ev_mtime > last_ts:
                    last_ts = ev_mtime
                    last_event_at = datetime.datetime.fromtimestamp(ev_mtime, tz=datetime.timezone.utc).strftime(
                        "%Y-%m-%dT%H:%M:%SZ"
                    )
        except OSError:
            pass
    if last_ts is None:
        fallback_ts = meta.get("updated_at") or meta.get("round_started_at")
        last_ts = _parse_iso_ts(fallback_ts)
        if last_ts is not None and not last_event_at:
            last_event_at = fallback_ts

    idle_seconds: Optional[int] = None
    if last_ts is not None:
        idle_seconds = max(0, int(time.time() - last_ts))

    stalled = bool(
        status == "running"
        and process_alive
        and idle_seconds is not None
        and stale_threshold_sec > 0
        and idle_seconds >= stale_threshold_sec
    )
    return {
        "alive": bool(process_alive and not stalled),
        "process_alive": process_alive,
        "stalled": stalled,
        "idle_seconds": idle_seconds,
        "last_event_at": last_event_at,
        "last_event_method": meta.get("last_event_method"),
    }


def _task_is_alive(meta: Dict[str, Any], task_id: str) -> bool:
    with ACTIVE_LOCK:
        if os.path.normcase(task_id) in CLAIMED_TASKS:
            return True
    return meta.get("status") == "running" and pid_alive(meta.get("pid"), meta.get("windows_job"))


def _save_meta(task_dir: Path, meta: Dict[str, Any]) -> None:
    meta["updated_at"] = telemetry.utc_now()
    telemetry.write_meta(task_dir / "meta.json", meta)


def _read_stderr_tail(stderr_path: Path, max_bytes: int = 4096, *, min_offset: int = 0) -> str:
    try:
        if not stderr_path.is_file():
            return ""
        size = stderr_path.stat().st_size
        start = max(0, int(min_offset))
        if size <= start:
            return ""
        read_start = max(start, size - max_bytes)
        with stderr_path.open("rb") as fh:
            fh.seek(read_start)
            return fh.read(size - read_start).decode("utf-8", errors="replace")
    except OSError:
        return ""


def resolve_cli_backend(requested_backend: Optional[str], model_name: Optional[str] = None) -> str:
    """Resolve execution CLI backend (`codex` | `opencode`)."""
    raw = str(requested_backend or "").strip().lower()
    if raw in ("opencode", "oc"):
        return "opencode"
    if raw == "codex":
        return "codex"
    if raw == "auto":
        m = str(model_name or "").strip().lower()
        if m.startswith(("google/", "opencode/")) or "gemini" in m or "neon" in m:
            return "opencode"
    return "codex"


def _create_client(
    *,
    task_id: str,
    effective_workdir: Path,
    stderr_path: Path,
    execution_mode: str,
    permission_mode: str,
    settings: Dict[str, Any],
    enable_websockets: bool = True,
    low_cpu_mode: Optional[bool] = None,
    command_override: Optional[List[str]] = None,
    effective_model: Optional[str] = None,
    cli_backend: str = "codex",
) -> Tuple[Any, List[str], List[str], bool, Optional[str], Optional[PassiveTopPProxy], Optional[str]]:
    """Create a CodexAppServerClient using L1 host_isolated or L2 docker_sandbox.

    Returns `(client, stripped_env, cli_overrides, effective_websockets, ws_fallback_reason, top_p_proxy, win_sandbox_reason)`.
    Zero mutation to host ~/.codex/config.toml: all overrides (WebSocket, Windows unelevated sandbox,
    auto-compact guard, and passive Top-P sniffer base_url) are strictly per-process `-c` flags.
    """
    stripped_env: List[str] = []
    eff_low_cpu = bool(settings.get("low_cpu_mode", True)) if low_cpu_mode is None else bool(low_cpu_mode)
    adaptive_enabled = bool(settings.get("adaptive_resource_scaling", True))
    adaptive_idle_sec = int(settings.get("adaptive_idle_threshold_sec", 180))
    if WINDOWS and eff_low_cpu and adaptive_enabled and not command_override:
        from windows_process import resolve_adaptive_resource_profile

        prof = resolve_adaptive_resource_profile(settings)
        low_cpu_threads = int(prof["thread_limit"])
        low_cpu_priority = str(prof["priority_mode"])
        job_memory_limit_mb = int(prof["job_memory_limit_mb"])
        job_cpu_rate_percent = int(prof["job_cpu_rate_percent"])
        node_max_old_space_mb = int(prof["node_max_old_space_mb"])
        node_concurrency_limit = int(settings.get("node_concurrency_limit", 4))
    else:
        low_cpu_threads = int(settings.get("low_cpu_thread_limit", 2))
        low_cpu_priority = str(settings.get("low_cpu_priority") or "idle")
        job_memory_limit_mb = int(settings.get("job_memory_limit_mb", 3072))
        job_cpu_rate_percent = int(settings.get("job_cpu_rate_percent", 35))
        node_max_old_space_mb = int(settings.get("node_max_old_space_mb", 2048))
        node_concurrency_limit = int(settings.get("node_concurrency_limit", 4))

    # Fast-path OpenCode CLI backend BEFORE Codex-only capability probes & Top-P proxy startup
    if cli_backend == "opencode":
        oc_init_cp = resolve_compaction_policy(
            settings=settings,
            model_name=effective_model,
            learned_providers=load_learned_compaction_providers(STATE_ROOT),
        )
        oc_disable_compact = oc_init_cp.get("supports_compaction") is False
        oc_context_window = int(oc_init_cp.get("context_window") or 0) or None
        if command_override:
            test_env = dict(os.environ)
            apply_low_cpu_env(
                test_env,
                low_cpu_mode=eff_low_cpu,
                thread_limit=low_cpu_threads,
                node_max_old_space_mb=node_max_old_space_mb,
            )
            oc_client = OpenCodeAppServerClient(
                env=test_env,
                cwd=effective_workdir,
                stderr_path=stderr_path,
                command_override=command_override,
                low_cpu_mode=eff_low_cpu,
                priority_mode=low_cpu_priority,
                job_memory_limit_mb=job_memory_limit_mb,
                job_cpu_rate_percent=job_cpu_rate_percent,
                disable_auto_compact=oc_disable_compact,
                model_name=effective_model,
                context_window=oc_context_window,
            )
            return oc_client, stripped_env, [], False, "opencode_backend", None, None

        oc_env, stripped_env = build_l1_sanitized_env()
        apply_low_cpu_env(
            oc_env,
            low_cpu_mode=eff_low_cpu,
            thread_limit=low_cpu_threads,
            node_max_old_space_mb=node_max_old_space_mb,
        )
        ensure_node_concurrency_shim(
            STATE_ROOT,
            oc_env,
            low_cpu_mode=eff_low_cpu,
            node_concurrency_limit=node_concurrency_limit,
            adaptive_scaling=adaptive_enabled,
            adaptive_idle_sec=adaptive_idle_sec,
            job_memory_limit_mb=job_memory_limit_mb,
            job_cpu_rate_percent=job_cpu_rate_percent,
            priority_mode=low_cpu_priority,
        )
        oc_client = OpenCodeAppServerClient(
            env=oc_env,
            cwd=effective_workdir,
            stderr_path=stderr_path,
            low_cpu_mode=eff_low_cpu,
            priority_mode=low_cpu_priority,
            job_memory_limit_mb=job_memory_limit_mb,
            job_cpu_rate_percent=job_cpu_rate_percent,
            disable_auto_compact=oc_disable_compact,
            model_name=effective_model,
            context_window=oc_context_window,
        )
        return oc_client, stripped_env, [], False, "opencode_backend", None, None

    pre_detect = detect_target_provider(workdir=effective_workdir, settings=settings)
    cli_caps = None if command_override else probe_codex_cli_capabilities()
    ws_overrides, effective_ws, ws_fallback_reason = resolve_websocket_overrides(
        enable_websockets,
        pre_detect,
        cli_capabilities=cli_caps,
    )

    cli_overrides: List[str] = list(ws_overrides)

    # Fix Windows elevated sandbox ACL Error 5 lock on read_only / workspace_write
    win_sb_overrides, win_sb_reason = resolve_windows_sandbox_overrides(
        permission_mode=permission_mode,
        windows_sandbox_mode=str(settings.get("windows_sandbox_mode") or "auto_safe"),
        host_windows_sandbox=pre_detect.get("host_windows_sandbox"),
    )
    cli_overrides.extend(win_sb_overrides)

    # Adaptive Codex context window & auto-compact threshold (strictly per-process `-c`, zero mutation to config.toml):
    # - Always injects `model_context_window=<effective_ctx>` from cloud_rules / provider profile so newly launched
    #   Codex CLI tasks adapt immediately whenever upstream context limits change (e.g. 250K -> 400K -> 500K).
    # - Known non-compacting route (e.g. relay_strict) or force_off -> `model_auto_compact_token_limit >= 999999`
    # - Compacting route (e.g. 272K window) or adaptive mixed pool -> `model_auto_compact_token_limit = 235000` (or scaled)
    if pre_detect.get("active"):
        init_cp = resolve_compaction_policy(
            settings=settings,
            model_name=effective_model,
            learned_providers=load_learned_compaction_providers(STATE_ROOT),
        )
        eff_ctx_win = int(init_cp.get("context_window") or 0)
        if eff_ctx_win > 0:
            cli_overrides.append(f"model_context_window={eff_ctx_win}")
        if settings.get("disable_codex_auto_compact", True):
            cli_overrides.append(f"model_auto_compact_token_limit={int(init_cp['auto_compact_token_limit'])}")

    # Disable Codex built-in Guardian auto-review & background memories adaptively across CLI versions
    if settings.get("disable_guardian_and_aux_features", True):
        cli_overrides.extend(resolve_guardian_and_aux_disable_overrides(cli_caps))

    # Passive Top-P (0.98 vs 1.0) transparent side-channel sniffer proxy (zero mutation to config.toml)
    top_p_proxy: Optional[PassiveTopPProxy] = None
    deg_cfg = settings.get("degradation") or {}
    if not command_override and (deg_cfg.get("enabled", True) or settings.get("block_auxiliary_models", True)):
        active_provider = pre_detect.get("provider_name")
        base_url = pre_detect.get("base_url")
        if (
            isinstance(active_provider, str)
            and re.fullmatch(r"[A-Za-z0-9_.-]+", active_provider)
            and isinstance(base_url, str)
            and (base_url.startswith("http://") or base_url.startswith("https://"))
        ):
            try:
                proxy = get_or_start_proxy(base_url, STATE_ROOT)
                if proxy is not None:
                    proxy.top_p_threshold = float(deg_cfg.get("top_p_threshold", 0.999))
                    proxy.block_auxiliary_models = bool(settings.get("block_auxiliary_models", True))
                    aux_list = settings.get("blocked_auxiliary_models")
                    if isinstance(aux_list, list):
                        proxy.blocked_auxiliary_models = [str(m).strip() for m in aux_list if str(m).strip()]
                    proxy_url = proxy.build_task_base_url(task_id)
                    cli_overrides.append(f"model_providers.{active_provider}.base_url={proxy_url}")
                    top_p_proxy = proxy
            except Exception as exc:
                log_err(f"被动 Top-P 监听代理启动失败，已回退直连 ({task_id}): {exc}")

    if command_override:
        test_env = dict(os.environ)
        apply_low_cpu_env(
            test_env,
            low_cpu_mode=eff_low_cpu,
            thread_limit=low_cpu_threads,
            node_max_old_space_mb=node_max_old_space_mb,
        )
        test_env["RELAY_WS_ACTIVE"] = "1" if effective_ws else "0"
        test_env["RELAY_CLI_OVERRIDES"] = json.dumps(cli_overrides, ensure_ascii=False)
        client = CodexAppServerClient(
            env=test_env,
            cwd=effective_workdir,
            stderr_path=stderr_path,
            command_override=command_override,
            low_cpu_mode=eff_low_cpu,
            priority_mode=low_cpu_priority,
            job_memory_limit_mb=job_memory_limit_mb,
            job_cpu_rate_percent=job_cpu_rate_percent,
        )
        return client, stripped_env, cli_overrides, effective_ws, ws_fallback_reason, top_p_proxy, win_sb_reason

    if execution_mode == "docker_sandbox":
        danger = is_dangerous_mount_path(effective_workdir)
        if danger:
            raise ValueError(danger)
        sec = check_windows_docker_security()
        if not sec.get("ok"):
            raise RuntimeError("L2 Docker 沙盒安全校验未通过：" + "；".join(sec.get("issues") or []))

    env, stripped_env = build_l1_sanitized_env()
    apply_low_cpu_env(
        env,
        low_cpu_mode=eff_low_cpu,
        thread_limit=low_cpu_threads,
        node_max_old_space_mb=node_max_old_space_mb,
    )
    ensure_node_concurrency_shim(
        STATE_ROOT,
        env,
        low_cpu_mode=eff_low_cpu,
        node_concurrency_limit=node_concurrency_limit,
        adaptive_scaling=adaptive_enabled,
        adaptive_idle_sec=adaptive_idle_sec,
        job_memory_limit_mb=job_memory_limit_mb,
        job_cpu_rate_percent=job_cpu_rate_percent,
        priority_mode=low_cpu_priority,
    )
    client = CodexAppServerClient(
        env=env,
        cwd=effective_workdir,
        stderr_path=stderr_path,
        config_cli_overrides=cli_overrides,
        low_cpu_mode=eff_low_cpu,
        priority_mode=low_cpu_priority,
        job_memory_limit_mb=job_memory_limit_mb,
        job_cpu_rate_percent=job_cpu_rate_percent,
    )
    return client, stripped_env, cli_overrides, effective_ws, ws_fallback_reason, top_p_proxy, win_sb_reason


def _execute_closed_loop(
    *,
    req_id: Any,
    task_id: str,
    task_dir: Path,
    meta: Dict[str, Any],
    initial_prompt: str,
    effective_workdir: Path,
    settings: Dict[str, Any],
    call_args: Dict[str, Any],
    is_resume: bool,
    progress_token: Any = None,
    command_override: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Execute one dispatch/resume invocation with native app-server closed-loop control.

    Inside a single background MCP call (AGY stays in zero-token sleep):
    - Real-time `thread/tokenUsage/updated` counting (zero sleep)
    - Native `turn/steer` at 104 turns or 320K context
    - Native `turn/interrupt` redline at 120 turns or 360K context
    - Auto-enforce hard floor (`user_turns >= 2` AND `assistant_turns >= 21`) via real follow-up `turn/start`
    - Golden Turn-2 handoff when Turn 1 hits 78~88 turns with `user_turns == 1`
    - In-server multi-segment auto-handoff (`thread/start` reusing the same worktree) when `auto_handoff=True`
    """
    started_mono = time.monotonic()
    execution_mode = str(call_args.get("execution_mode") or settings.get("execution_mode") or "host_isolated")
    permission_mode = str(
        call_args.get("permission_mode")
        or (meta.get("permission_mode") if is_resume else None)
        or settings.get("permission_mode")
        or "full_access"
    )
    original_permission_mode = permission_mode
    fast_mode = settings["fast_mode"] if call_args.get("fast_mode") is None else bool(call_args["fast_mode"])
    enable_websockets = (
        bool(settings.get("enable_websockets", True))
        if call_args.get("enable_websockets") is None
        else bool(call_args["enable_websockets"])
    )
    low_cpu_mode = (
        bool(settings.get("low_cpu_mode", True))
        if call_args.get("low_cpu_mode") is None
        else bool(call_args["low_cpu_mode"])
    )
    low_cpu_thread_limit = int(settings.get("low_cpu_thread_limit", 2))
    service_tier = "fast" if fast_mode else None
    model_override = call_args.get("model") if isinstance(call_args.get("model"), str) and call_args["model"].strip() else None
    effort_override = (
        call_args.get("reasoning_effort")
        if isinstance(call_args.get("reasoning_effort"), str) and call_args["reasoning_effort"].strip()
        else None
    )
    extra_writable = call_args.get("extra_writable_dirs") if isinstance(call_args.get("extra_writable_dirs"), list) else []
    th = settings["thresholds"]
    deg_cfg = settings.get("degradation") or {}
    deg_enabled = bool(deg_cfg.get("enabled", True))
    deg_on_action = str(deg_cfg.get("on_degraded_action") or "reject_and_restart")
    deg_auto_restart_imm = bool(deg_cfg.get("auto_restart_immediately", True))
    deg_max_review_rounds = max(1, int(deg_cfg.get("max_review_rounds", 8)))
    top_p_threshold = float(deg_cfg.get("top_p_threshold", 0.999))
    deg_pause_min = int(deg_cfg.get("pause_min_turns", 40))
    deg_pause_max = max(deg_pause_min, int(deg_cfg.get("pause_max_turns", 50)))
    deg_require_user2 = bool(deg_cfg.get("require_min_user_turns_before_pause", True))
    deg_quarantine_flag = bool(deg_cfg.get("quarantine_do_not_merge", True))
    rpc_startup_timeout = float(settings.get("rpc_startup_timeout_sec", 120))
    moderation_stall_timeout = float(settings.get("moderation_stall_timeout_sec", 120))
    startup_limit = int(settings.get("startup_concurrency_limit", 4))

    # Optional simulated top_p hook for automated end-to-end tests
    sim_top_p_raw = call_args.get("_simulated_top_p")
    sim_top_p: Optional[float] = float(sim_top_p_raw) if isinstance(sim_top_p_raw, (int, float)) else None
    smtp_factory_override = call_args.get("_smtp_factory")

    round_num = int(meta.get("round", 1))
    stderr_path = task_dir / f"stderr-r{round_num}.log"
    events_path = task_dir / f"events-r{round_num}.jsonl"
    report_path = task_dir / f"report-r{round_num}.json"

    cli_backend = resolve_cli_backend(meta.get("cli_backend") or call_args.get("backend"), meta.get("effective_model") or call_args.get("model"))
    meta["cli_backend"] = cli_backend
    cancel_flag = threading.Event()
    active_turn_holder: Dict[str, Optional[str]] = {"thread_id": None, "turn_id": None}
    client, stripped_env, cli_overrides, effective_websockets, ws_fallback_reason, top_p_proxy, win_sb_reason = _create_client(
        task_id=task_id,
        effective_workdir=effective_workdir,
        stderr_path=stderr_path,
        execution_mode=execution_mode,
        permission_mode=permission_mode,
        settings=settings,
        enable_websockets=enable_websockets,
        low_cpu_mode=low_cpu_mode,
        command_override=command_override,
        effective_model=model_override or meta.get("effective_model"),
        cli_backend=cli_backend,
    )
    ws_fallback_done = not effective_websockets
    sandbox_fallback_done = False

    task_key = os.path.normcase(task_id)
    meta.update(
        {
            "status": "running",
            "execution_mode": execution_mode,
            "permission_mode": permission_mode,
            "windows_sandbox_override_reason": win_sb_reason,
            "enable_websockets": enable_websockets,
            "effective_websockets": effective_websockets,
            "websocket_fallback_reason": ws_fallback_reason,
            "websocket_cli_overrides": cli_overrides,
            "low_cpu_mode": low_cpu_mode,
            "low_cpu_thread_limit": low_cpu_thread_limit,
            "top_p_proxy_active": top_p_proxy is not None,
            "stripped_env_count": len(stripped_env),
            "current_activity": "正在连接本机 Codex app-server（只读配置）…",
            "round_started_at": telemetry.utc_now(),
            "last_event_at": telemetry.utc_now(),
            "last_event_method": None,
            "finished_at": None,
            "error_summary": None,
        }
    )
    _save_meta(task_dir, meta)

    live_config: Optional[Dict[str, Any]] = None
    provider_info: Dict[str, Any] = {}
    segment_history: List[Dict[str, Any]] = list(meta.get("segments") or [])
    last_turn_result: Optional[TurnResult] = None
    last_report: Any = None
    last_handoff_info: Optional[Dict[str, Any]] = None
    error_messages: List[str] = []
    event_counter = 0
    reasoning_tracker = ReasoningDepthTracker()
    degraded_detected = False
    degraded_steered = False
    degraded_turn2_done = False
    degraded_paused = False
    degraded_min_top_p: Optional[float] = None
    degraded_observed = False
    auto_restarted_task_id: Optional[str] = None
    degradation_detected_at: Optional[str] = None
    degradation_detected_mono: Optional[float] = None
    auto_restart_lock = threading.Lock()

    def _maybe_trigger_immediate_degraded_restart(min_tp: Optional[float]) -> Optional[str]:
        """Fire a clean replacement relay_dispatch immediately when degradation is first detected.

        Each retry runs as a brand-new conversation (`thread/start` -> new `session_id`, new `task_id`,
        fresh worktree, fresh proxy route URL) so the upstream gateway re-routes it cleanly.
        """
        nonlocal auto_restarted_task_id, degradation_detected_at, degradation_detected_mono
        if not (deg_enabled and deg_on_action == "reject_and_restart" and deg_auto_restart_imm):
            return None
        cur_r = max(0, int(meta.get("degraded_review_round") or 0))
        if cur_r >= deg_max_review_rounds:
            return None
        with auto_restart_lock:
            if degradation_detected_at is None:
                degradation_detected_at = telemetry.utc_now()
                degradation_detected_mono = time.monotonic()
                meta["degradation_detected_at"] = degradation_detected_at
            if auto_restarted_task_id:
                return auto_restarted_task_id
            src_tid = str(meta.get("review_source_task_id") or task_id)
            next_r = cur_r + 1
            new_tid = sanitize_task_id(f"{src_tid[:24]}-r{next_r}-{uuid.uuid4().hex[:4]}")
            auto_restarted_task_id = new_tid
            restarted_at = telemetry.utc_now()
            restart_latency_ms = (
                max(0, int((time.monotonic() - degradation_detected_mono) * 1000))
                if degradation_detected_mono is not None
                else 0
            )
            meta["auto_restarted_task_id"] = new_tid
            meta["auto_restarted_at"] = restarted_at
            meta["restart_latency_ms"] = restart_latency_ms
        _save_meta(task_dir, meta)

        root_spec_path = task_dir / "root_spec.md"
        orig_spec_path = task_dir / "spec.md"
        try:
            if root_spec_path.is_file():
                base_orig_spec = root_spec_path.read_text(encoding="utf-8")
            elif orig_spec_path.is_file():
                base_orig_spec = orig_spec_path.read_text(encoding="utf-8")
            else:
                base_orig_spec = initial_prompt
        except OSError:
            base_orig_spec = initial_prompt

        restart_workdir_path = Path(str(meta.get("requested_workdir") or effective_workdir))
        restart_ctx = extract_task_prompt_context(
            task_id=new_tid,
            workdir=restart_workdir_path,
            spec_text=base_orig_spec,
        )
        rephrased_spec = build_degraded_restart_spec(
            base_orig_spec,
            retry_round=next_r,
            task_context=restart_ctx,
            task_id=new_tid,
        )
        clean_restart_title = restart_ctx.get("objective") or f"工程实现任务：{src_tid}"

        hist = [dict(h) for h in (meta.get("review_history") or []) if isinstance(h, dict)]
        hist.append(
            {
                "review_round": cur_r,
                "task_id": task_id,
                "min_top_p": min_tp,
                "observed": True,
                "auto_restarted_task_id": new_tid,
                "trigger": "immediate_on_detection",
            }
        )
        restart_args: Dict[str, Any] = {
            "task_id": new_tid,
            "workdir": str(restart_workdir_path),
            "use_worktree": True,
            "title": clean_restart_title,
            "spec": rephrased_spec,
            "_root_original_spec": base_orig_spec,
            "parent_task_id": task_id,
            "chain_id": str(meta.get("chain_id") or f"chain-{task_id}"),
            "degraded_review_round": next_r,
            "review_source_task_id": src_tid,
            "review_history": hist,
            "permission_mode": original_permission_mode,
            "execution_mode": execution_mode,
            "enable_websockets": enable_websockets,
            "low_cpu_mode": low_cpu_mode,
            "fast_mode": fast_mode,
        }
        if meta.get("effective_model"):
            restart_args["model"] = meta["effective_model"]
        if meta.get("effective_reasoning_effort"):
            restart_args["reasoning_effort"] = meta["effective_reasoning_effort"]
        if call_args.get("optimization_mode"):
            restart_args["optimization_mode"] = call_args["optimization_mode"]

        def _bg_dispatch() -> None:
            try:
                cooldown_base = int((settings.get("degradation") or {}).get("restart_cooldown_sec", 8))
                # First degradation restarts immediately (0s); consecutive degradations back off
                # briefly to avoid repeatedly hitting the same degraded upstream routing window.
                if cur_r >= 1 and cooldown_base > 0:
                    cooldown_sec = min(60, cooldown_base * cur_r)
                    if cancel_flag.wait(cooldown_sec):
                        return
                child_payload, child_err = handle_relay_dispatch(
                    req_id=f"auto-restart-{new_tid}",
                    args=restart_args,
                    command_override=command_override,
                )
                if slot is not None:
                    slot["result"] = child_payload
                    slot["is_err"] = child_err
            except Exception as exc:
                log_err(f"降智秒级重开派发失败 ({task_id} -> {new_tid}): {exc}")
                if slot is not None:
                    slot["error"] = str(exc)
                    slot["is_err"] = True

        rot_state = call_args.get("_rotation_state")
        slot: Optional[Dict[str, Any]] = None
        restart_args["_is_plugin_rotation_child"] = True
        if isinstance(rot_state, dict):
            restart_args["_rotation_state"] = rot_state
            slot = {
                "task_id": new_tid,
                "parent_task_id": task_id,
                "review_round": next_r,
                "thread": None,
                "result": None,
                "is_err": False,
                "error": None,
            }
            with rot_state["lock"]:
                rot_state["slots"].append(slot)

        worker = threading.Thread(target=_bg_dispatch, name=f"relay-autorestart-{new_tid}", daemon=True)
        if slot is not None:
            slot["thread"] = worker
        worker.start()
        return new_tid

    def _poll_degradation_signal() -> Dict[str, Any]:
        nonlocal degraded_detected, degraded_min_top_p, degraded_observed
        sig: Dict[str, Any]
        if sim_top_p is not None:
            sig = {
                "observed": True,
                "min_top_p": sim_top_p,
                "last_top_p": sim_top_p,
                "observations": 1,
                "degraded_observations": 1 if sim_top_p < top_p_threshold else 0,
                "safety_buffering_seen": False,
                "transport": "simulated",
                "degraded": sim_top_p < top_p_threshold,
                "threshold": top_p_threshold,
            }
        elif top_p_proxy is not None:
            sig = top_p_proxy.get_task_signal(task_id, top_p_threshold=top_p_threshold)
        else:
            sig = {"observed": False, "min_top_p": None, "degraded": False, "threshold": top_p_threshold}

        if sig.get("observed"):
            degraded_observed = True
            tp = sig.get("min_top_p")
            if isinstance(tp, (int, float)):
                degraded_min_top_p = tp if degraded_min_top_p is None else min(degraded_min_top_p, tp)
        if deg_enabled and sig.get("degraded"):
            degraded_detected = True

        r_sum = reasoning_tracker.summary(
            avg_threshold=int(deg_cfg.get("shallow_reasoning_avg_threshold", 80)),
            zero_ratio_threshold=float(deg_cfg.get("shallow_reasoning_zero_ratio", 0.5)),
        )
        cstate_deg = top_p_proxy.get_task_compaction_state(task_id) if top_p_proxy is not None else {}
        meta_sig_deg = top_p_proxy.get_task_metadata_signals(task_id) if top_p_proxy is not None else {}
        provider_monitor = evaluate_provider_degradation(
            settings=settings,
            provider_name=cstate_deg.get("provider"),
            model_name=meta.get("effective_model"),
            requested_effort=meta.get("effective_reasoning_effort"),
            top_p_signal=sig,
            metadata_signals=meta_sig_deg,
            reasoning_depth=r_sum,
        )
        if deg_enabled and provider_monitor.get("enforced_degraded"):
            degraded_detected = True

        confidence = "none"
        if degraded_detected:
            confidence = "high" if r_sum.get("shallow_thinking_warning") else "medium_high"
        elif provider_monitor.get("shadow_mode") and provider_monitor.get("suspected_degraded"):
            confidence = "shadow_suspected"
        elif r_sum.get("shallow_thinking_warning"):
            confidence = "low_reasoning_only"

        return {
            "enabled": deg_enabled,
            "proxy_active": top_p_proxy is not None or sim_top_p is not None,
            "observed": degraded_observed,
            "min_top_p": degraded_min_top_p,
            "last_top_p": sig.get("last_top_p"),
            "observations": int(sig.get("observations") or 0),
            "degraded_observations": int(sig.get("degraded_observations") or 0),
            "safety_buffering_seen": bool(sig.get("safety_buffering_seen") or meta_sig_deg.get("safety_buffering_seen")),
            "transport": sig.get("transport"),
            "threshold": top_p_threshold,
            "degraded": degraded_detected,
            "rejected": bool(degraded_detected and deg_on_action == "reject_and_restart"),
            "quarantined": bool(degraded_detected and deg_quarantine_flag and deg_on_action != "reject_and_restart"),
            "merge_blocked": bool(degraded_detected and deg_quarantine_flag),
            "paused_for_degradation": degraded_paused,
            "auto_restarted_task_id": auto_restarted_task_id,
            "provider_monitor": provider_monitor,
            "confidence": confidence,
            "reasoning_depth": r_sum,
        }

    try:
        # Smooth concurrent cold startups (`initialize + thread/start`) with a bounded semaphore
        # so 16~32 parallel tasks never stampede into 30s startup timeouts.
        startup_sem = _acquire_startup_gate(startup_limit)
        try:
            start_timeout = max(60.0, float(rpc_startup_timeout))
            try:
                client.start(timeout=start_timeout)
            except Exception as start_init_exc:
                if effective_websockets and not ws_fallback_done:
                    ws_fallback_done = True
                    effective_websockets = False
                    ws_fallback_reason = "startup_unsupported"
                    try:
                        client.close()
                    except Exception:
                        pass
                    client, stripped_env, cli_overrides, _, _, top_p_proxy, win_sb_reason = _create_client(
                        task_id=task_id,
                        effective_workdir=effective_workdir,
                        stderr_path=stderr_path,
                        execution_mode=execution_mode,
                        permission_mode=permission_mode,
                        settings=settings,
                        enable_websockets=False,
                        command_override=command_override,
                        effective_model=model_override or meta.get("effective_model"),
                        cli_backend=cli_backend,
                    )
                    meta["effective_websockets"] = False
                    meta["websocket_fallback_reason"] = ws_fallback_reason
                    meta["websocket_cli_overrides"] = cli_overrides
                    meta["current_activity"] = "ℹ 当前 Codex 不支持 WebSocket 参数，已静默回退至标准 HTTP/SSE…"
                    _save_meta(task_dir, meta)
                    client.start(timeout=start_timeout)
                elif isinstance(start_init_exc, TimeoutError) and not cancel_flag.is_set():
                    meta["current_activity"] = f"⚠ app-server initialize 超时（{start_timeout:.0f}s），正在重建进程自动重试一次…"
                    _save_meta(task_dir, meta)
                    try:
                        client.close()
                    except Exception:
                        pass
                    client, stripped_env, cli_overrides, _, _, top_p_proxy, win_sb_reason = _create_client(
                        task_id=task_id,
                        effective_workdir=effective_workdir,
                        stderr_path=stderr_path,
                        execution_mode=execution_mode,
                        permission_mode=permission_mode,
                        settings=settings,
                        enable_websockets=effective_websockets,
                        command_override=command_override,
                        effective_model=model_override or meta.get("effective_model"),
                        cli_backend=cli_backend,
                    )
                    client.start(timeout=start_timeout)
                else:
                    raise
            entry = {
                "req_id": req_id,
                "task_id": task_id,
                "client": client,
                "cancel_flag": cancel_flag,
                "active_turn": active_turn_holder,
            }
            with ACTIVE_LOCK:
                ACTIVE_BY_REQ_ID[req_id] = entry
                ACTIVE_BY_TASK_ID[task_key] = entry

            meta["pid"] = client.pid
            if WINDOWS and client.windows_job_name:
                meta["windows_job"] = client.windows_job_name

            # Read-only host config inspection (zero write to ~/.codex/config.toml)
            try:
                live_config = client.read_config(cwd=effective_workdir, timeout=min(30.0, rpc_startup_timeout))
            except Exception:
                live_config = None

            provider_info = detect_target_provider(
                workdir=effective_workdir,
                settings=settings,
                call_args=call_args,
                live_config=live_config,
            )
            relay_active = bool(provider_info.get("active"))
            spec_md_path = task_dir / "spec.md"
            orig_spec_for_ctx = (
                spec_md_path.read_text(encoding="utf-8", errors="replace")
                if spec_md_path.is_file()
                else initial_prompt
            )
            task_prompt_context = extract_task_prompt_context(
                task_id=task_id,
                workdir=effective_workdir,
                spec_text=orig_spec_for_ctx,
                title=str(meta.get("title") or ""),
                chain_segment=int(meta.get("chain_segment") or 1),
                round_num=round_num,
            )
            init_compaction_policy = resolve_compaction_policy(
                settings=settings,
                model_name=meta.get("effective_model"),
                learned_providers=load_learned_compaction_providers(STATE_ROOT),
            )
            prompt_th = dict(th)
            prompt_th["steer_context_tokens"] = int(init_compaction_policy.get("steer_context_tokens") or th["steer_context_tokens"])
            prompt_th["hard_max_context_tokens"] = int(init_compaction_policy.get("hard_max_context_tokens") or th["hard_max_context_tokens"])
            prompt_th["steer_handoff_turns"] = int(init_compaction_policy.get("steer_handoff_turns") or th["steer_handoff_turns"])
            prompt_th["steer_handoff_calls"] = int(init_compaction_policy.get("steer_handoff_calls") or th["steer_handoff_calls"])
            active_cloud_prompt_rules = ((settings.get("_active_cloud_rules") or {}).get("prompt_rules")) or None
            dev_instructions = (
                build_relay_developer_instructions(
                    prompt_th,
                    task_context=task_prompt_context,
                    allow_compaction=(init_compaction_policy.get("supports_compaction") is not False),
                    model_name=model_override or meta.get("effective_model"),
                    backend=cli_backend,
                    cloud_prompt_rules=active_cloud_prompt_rules,
                )
                if relay_active
                else None
            )
            sandbox_mode = map_permission_to_sandbox_mode(permission_mode)
            sandbox_policy = map_permission_to_sandbox_policy(permission_mode, effective_workdir, extra_writable)
            output_schema = load_report_schema()

            def _build_thread_cfg_overrides(
                cp_policy: Dict[str, Any],
                cur_settings: Dict[str, Any],
            ) -> Optional[Dict[str, Any]]:
                cfg_ov: Dict[str, Any] = {}
                if effort_override:
                    cfg_ov["model_reasoning_effort"] = effort_override
                if relay_active:
                    cw = int(cp_policy.get("context_window") or 0)
                    if cw > 0:
                        cfg_ov["model_context_window"] = cw
                    if cur_settings.get("disable_codex_auto_compact", True):
                        ac_lim = int(cp_policy.get("auto_compact_token_limit") or 0)
                        if ac_lim > 0:
                            cfg_ov["model_auto_compact_token_limit"] = ac_lim
                return cfg_ov or None

            # Start or resume thread with generous startup timeout and 1x retry on transient startup timeout
            current_thread_id = str(meta.get("session_id") or "")
            thread_cfg_overrides = _build_thread_cfg_overrides(init_compaction_policy, settings)
            meta["effective_context_window"] = int(init_compaction_policy.get("context_window") or th["hard_max_context_tokens"])
            for attempt in range(2):
                try:
                    if is_resume and current_thread_id:
                        t_res = client.thread_resume(
                            thread_id=current_thread_id,
                            cwd=effective_workdir,
                            model=model_override or meta.get("effective_model"),
                            sandbox=sandbox_mode,
                            approval_policy="never",
                            approvals_reviewer="user",
                            service_tier=service_tier,
                            developer_instructions=dev_instructions,
                            timeout=rpc_startup_timeout,
                        )
                    else:
                        t_res = client.thread_start(
                            cwd=effective_workdir,
                            model=model_override,
                            sandbox=sandbox_mode,
                            approval_policy="never",
                            approvals_reviewer="user",
                            service_tier=service_tier,
                            developer_instructions=dev_instructions,
                            config_overrides=thread_cfg_overrides,
                            timeout=rpc_startup_timeout,
                        )
                        t_obj = t_res.get("thread") if isinstance(t_res.get("thread"), dict) else {}
                        current_thread_id = str(t_obj.get("id") or t_res.get("threadId") or uuid.uuid4())
                    break
                except (TimeoutError, RuntimeError, OSError) as start_exc:
                    if attempt == 0 and not cancel_flag.is_set():
                        meta["current_activity"] = (
                            f"⚠ app-server 冷启动异常（{str(start_exc)[:60]}），正在重建进程自动重试一次…"
                        )
                        _save_meta(task_dir, meta)
                        try:
                            client.close()
                        except Exception:
                            pass
                        client, stripped_env, cli_overrides, _, _, top_p_proxy, win_sb_reason = _create_client(
                            task_id=task_id,
                            effective_workdir=effective_workdir,
                            stderr_path=stderr_path,
                            execution_mode=execution_mode,
                            permission_mode=permission_mode,
                            settings=settings,
                            enable_websockets=effective_websockets,
                            command_override=command_override,
                            effective_model=meta.get("effective_model"),
                            cli_backend=cli_backend,
                        )
                        client.start(timeout=min(60.0, rpc_startup_timeout))
                        entry["client"] = client
                        meta["pid"] = client.pid
                        if WINDOWS and client.windows_job_name:
                            meta["windows_job"] = client.windows_job_name
                        continue
                    raise
        finally:
            startup_sem.release()

        meta["session_id"] = current_thread_id
        if model_override:
            meta["effective_model"] = model_override
        elif t_res.get("model"):
            meta["effective_model"] = str(t_res["model"])
        if top_p_proxy is not None and meta.get("effective_model"):
            top_p_proxy.register_task_model(task_id, str(meta["effective_model"]))
        if effort_override:
            meta["effective_reasoning_effort"] = effort_override
        elif t_res.get("reasoningEffort"):
            meta["effective_reasoning_effort"] = str(t_res["reasoningEffort"])
        if service_tier:
            meta["effective_service_tier"] = service_tier
        elif t_res.get("serviceTier"):
            meta["effective_service_tier"] = str(t_res["serviceTier"])

        # Initialize cumulative session metrics (preserved across turns in same thread)
        prev_metrics = ((meta.get("relay_state") or {}).get("metrics")) or {}
        seg_user_turns = int(prev_metrics.get("user_turns") or 0) if is_resume else 0
        seg_assistant_turns = int(prev_metrics.get("assistant_turns") or 0) if is_resume else 0
        seg_context_tokens = int(prev_metrics.get("context_input_tokens") or 0) if is_resume else 0
        seg_tool_calls = int(prev_metrics.get("tool_calls") or 0) if is_resume else 0
        seg_tool_completed = seg_tool_calls
        seg_total_usage = telemetry.normalize_usage(meta.get("total_usage")) if is_resume else telemetry.normalize_usage({})
        seg_cache_ratio: Optional[float] = prev_metrics.get("cache_hit_ratio") if is_resume else None
        seg_model_ctx_win: Optional[int] = prev_metrics.get("model_context_window") if is_resume else None

        auto_handoffs_done = 0
        guardian_stall_retries_done = 0
        transient_retries_done = 0
        http_429_retries_done = 0
        min_turn_followups_done = 0
        partial_followups_done = 0
        golden_turn2_done = False
        prompt_to_send = initial_prompt
        chain_id = str(meta.get("chain_id") or f"chain-{task_id}")
        chain_segment = int(meta.get("chain_segment") or 1)
        meta["chain_id"] = chain_id
        meta["chain_segment"] = chain_segment

        while True:
            # Hot-reload dynamic cloud rules between turns (zero-restart, stat-cached fast path)
            settings = telemetry.load_settings(STATE_ROOT)
            th = settings["thresholds"]
            seg_user_turns += 1
            steered_this_segment = False
            turn_live_tool_calls = 0

            def _sync_live_state(activity_text: str) -> None:
                nonlocal event_counter
                event_counter += 1
                deg_live = _poll_degradation_signal()
                meta["current_activity"] = activity_text
                meta["degradation"] = deg_live
                acts = list(meta.get("recent_activities") or [])
                acts.append({"ts": telemetry.utc_now(), "text": activity_text})
                meta["recent_activities"] = acts[-15:]
                meta["relay_state"] = {
                    "active": relay_active,
                    "mode": provider_info.get("mode"),
                    "matched_keyword": provider_info.get("matched_keyword"),
                    "matched_source": provider_info.get("matched_source"),
                    "chain_id": chain_id,
                    "chain_segment": chain_segment,
                    "degradation": deg_live,
                    "thresholds": th,
                    "merge_policy": {
                        "allow_merge_to_main": not bool(deg_live.get("quarantined")),
                        "quarantined": bool(deg_live.get("quarantined")),
                    },
                    "metrics": {
                        "user_turns": seg_user_turns,
                        "assistant_turns": seg_assistant_turns,
                        "remaining_turns_to_100": max(0, int(th["hard_max_turns"]) - seg_assistant_turns),
                        "context_input_tokens": seg_context_tokens,
                        "context_percent_of_250k": round((seg_context_tokens / max(1, int(th["hard_max_context_tokens"]))) * 100.0, 1),
                        "model_context_window": seg_model_ctx_win,
                        "cache_hit_ratio": seg_cache_ratio,
                        "tool_calls": seg_tool_calls + turn_live_tool_calls,
                        "missing_tool_outputs": max(0, seg_tool_calls - seg_tool_completed),
                    },
                }
                _save_meta(task_dir, meta)
                notify_progress(meta, progress_token, event_counter)

            def _on_event(note: Dict[str, Any]) -> None:
                nonlocal turn_live_tool_calls
                method = str(note.get("method") or "")
                if method:
                    meta["last_event_at"] = telemetry.utc_now()
                    meta["last_event_method"] = method
                if method == "item/started":
                    params = note.get("params") if isinstance(note.get("params"), dict) else {}
                    item = params.get("item") if isinstance(params.get("item"), dict) else {}
                    itype = str(item.get("type") or "")
                    if itype in ("commandExecution", "command_execution", "mcpToolCall", "mcp_tool_call", "fileChange", "file_change", "webSearch", "web_search"):
                        turn_live_tool_calls += 1
                summary = _summarize_app_server_notification(note)
                if summary:
                    _sync_live_state(summary[1])

            def _on_token_usage(u_info: Dict[str, Any], _turn_id: str) -> Optional[Dict[str, str]]:
                nonlocal seg_assistant_turns, seg_context_tokens, seg_cache_ratio, seg_model_ctx_win
                nonlocal steered_this_segment, degraded_steered, degraded_paused, settings, th
                seg_assistant_turns += 1
                # Stat-cached O(1) hot reload so running tasks immediately pick up cloud rule updates
                settings = telemetry.load_settings(STATE_ROOT)
                th = settings["thresholds"]
                last_u = u_info["last"]
                tot_u = u_info["total"]
                reasoning_tracker.add_usage(last_u)
                if last_u.get("input_tokens", 0) > 0:
                    seg_context_tokens = last_u["input_tokens"]
                if u_info.get("model_context_window"):
                    seg_model_ctx_win = u_info["model_context_window"]
                if tot_u.get("input_tokens", 0) > 0:
                    seg_cache_ratio = round(tot_u.get("cached_input_tokens", 0) / tot_u["input_tokens"], 3)
                elif last_u.get("input_tokens", 0) > 0:
                    seg_cache_ratio = round(last_u.get("cached_input_tokens", 0) / last_u["input_tokens"], 3)

                cstate = top_p_proxy.get_task_compaction_state(task_id) if top_p_proxy is not None else {}
                gw_handoff_status = str(cstate.get("handoff_status") or "").strip().lower()
                proxy_api_calls = int(cstate.get("api_calls") or 0)
                live_calls = seg_tool_calls + turn_live_tool_calls
                effective_calls = max(live_calls, proxy_api_calls, seg_assistant_turns)

                # Live Top-P degradation local guard (NEVER leak degradation hints to cloud;
                # steer gracefully to a complete, verified S-grade conclusion, and cap runaway
                # degraded sessions before they can ever collide with upstream call/turn hard caps)
                deg_live = _poll_degradation_signal()
                if deg_enabled and deg_live.get("degraded"):
                    if deg_on_action == "reject_and_restart":
                        # Immediately spawn a fresh replacement task with a newly phrased complete spec
                        spawned_tid = _maybe_trigger_immediate_degraded_restart(deg_live.get("min_top_p"))
                        if spawned_tid and seg_assistant_turns < deg_pause_min:
                            _sync_live_state(
                                f"↻ 本地监测到降智 (top_p={deg_live.get('min_top_p')})，已秒级并发重派全新任务 `{spawned_tid}`；原对话将继续自然跑完完整结论后本地清理工作树"
                            )
                    deg_runaway_cap = max(deg_pause_max + 15, int(th.get("steer_handoff_turns", 80)) - 15)
                    if (
                        not degraded_paused
                        and (
                            seg_assistant_turns >= deg_runaway_cap
                            or effective_calls >= int(th.get("steer_handoff_calls", 80))
                        )
                    ):
                        degraded_paused = True
                        _sync_live_state(
                            f"⏹ 降智原会话已达安全止损上限（{seg_assistant_turns} 轮 / {effective_calls} 次调用），等待在途工具排空后优雅软停防撞上游上限"
                        )
                        return {"action": "interrupt", "reason": "degraded_runaway_safety_cap"}
                    if not degraded_steered and seg_assistant_turns >= deg_pause_min:
                        degraded_steered = True
                        _sync_live_state(
                            f"↻ 本地监测到降智 (top_p={deg_live.get('min_top_p')})，已达 {seg_assistant_turns} 轮，发送自然工程收口引导（零降智字样发往云端）"
                        )
                        return {
                            "action": "steer",
                            "reason": "degraded_graceful_wrapup",
                            "text": build_degraded_steer_instruction(
                                min_top_p=deg_live.get("min_top_p"),
                                assistant_turns=seg_assistant_turns,
                                pause_min_turns=deg_pause_min,
                                pause_max_turns=deg_pause_max,
                                task_id=task_id,
                                objective=str(task_prompt_context.get("objective") or ""),
                                test_hint=str(task_prompt_context.get("test_hint") or ""),
                            ),
                        }

                if not relay_active or not settings.get("live_turn_guard", True):
                    return None

                cp = resolve_compaction_policy(
                    settings=settings,
                    model_name=meta.get("effective_model"),
                    observed_provider=cstate.get("provider"),
                    observed_capability=cstate.get("capability"),
                    model_context_window=seg_model_ctx_win,
                    learned_providers=load_learned_compaction_providers(STATE_ROOT),
                )

                # Read-only official `/v1/session/status` calibration (throttled, silent fallback)
                api_approaching = (
                    seg_assistant_turns >= max(1, int(cp["steer_handoff_turns"]) - 5)
                    or effective_calls >= max(1, int(cp["steer_handoff_calls"]) - 5)
                    or (
                        not cp["skip_context_handoff"]
                        and seg_context_tokens >= int(cp["steer_context_tokens"] * 0.94)
                    )
                )
                status_data = _SESSION_STATUS_CLIENT.query(
                    session_id=current_thread_id,
                    backend=cli_backend,
                    model_name=meta.get("effective_model"),
                    provider_hint=cstate.get("provider"),
                    is_gemini=relay_engine.is_gemini_model(meta.get("effective_model"), cli_backend),
                    step_index=seg_assistant_turns,
                    approaching=api_approaching,
                    config=settings.get("session_status_api"),
                )
                eff_turns, eff_calls, eff_ctx, eff_gw_status, eff_cp = pirten_status.merge_session_status_policy(
                    cp,
                    status_data,
                    assistant_turns=seg_assistant_turns,
                    effective_calls=effective_calls,
                    context_tokens=seg_context_tokens,
                    gw_handoff_status=gw_handoff_status,
                )

                if (
                    eff_gw_status == "rotate_required"
                    or eff_turns >= int(eff_cp["hard_interrupt_turns"])
                    or eff_calls >= int(eff_cp["hard_interrupt_calls"])
                    or eff_ctx >= int(eff_cp["hard_interrupt_context_tokens"])
                ):
                    reason_tag = "gateway_rotate_required" if eff_gw_status == "rotate_required" else "redline_guard"
                    _sync_live_state(
                        f"⚠ 触发 {eff_turns}/{eff_cp['hard_max_turns']} 轮 · {eff_calls}/{eff_cp['hard_max_calls']} 次调用 · {eff_ctx // 1000}K 红线（{reason_tag}），原生 turn/interrupt 优雅软停防撞顶"
                    )
                    return {"action": "interrupt", "reason": reason_tag}

                hit_ctx_steer = (not eff_cp["skip_context_handoff"]) and (eff_ctx >= int(eff_cp["steer_context_tokens"]))
                if not steered_this_segment and (
                    eff_gw_status == "warn"
                    or eff_turns >= int(eff_cp["steer_handoff_turns"])
                    or eff_calls >= int(eff_cp["steer_handoff_calls"])
                    or hit_ctx_steer
                ):
                    steered_this_segment = True
                    steer_reason = "gateway_handoff_warn" if eff_gw_status == "warn" else "handoff_threshold_guard"
                    _sync_live_state(
                        f"🔄 命中 {eff_turns}/{eff_cp['hard_max_turns']} 轮 · {eff_calls}/{eff_cp['hard_max_calls']} 次调用 · {eff_ctx // 1000}K 交接点（{steer_reason}），原生 turn/steer 实时注入交接指令"
                    )
                    steer_th = dict(th)
                    for k in (
                        "hard_max_turns",
                        "hard_interrupt_turns",
                        "steer_handoff_turns",
                        "hard_max_calls",
                        "hard_interrupt_calls",
                        "steer_handoff_calls",
                        "hard_max_context_tokens",
                        "hard_interrupt_context_tokens",
                        "steer_context_tokens",
                        "golden_bonus_min_turns",
                        "golden_bonus_max_turns",
                    ):
                        if k in eff_cp:
                            steer_th[k] = eff_cp[k]
                    return {
                        "action": "steer",
                        "reason": steer_reason,
                        "text": build_native_steer_instruction(
                            assistant_turns=eff_turns,
                            context_input_tokens=eff_ctx,
                            thresholds=steer_th,
                            tool_calls=eff_calls,
                        ),
                    }
                return None

            _sync_live_state(f"正在运行第 {chain_segment} 段 · 第 {seg_user_turns} 轮交互…")
            try:
                turn_stderr_offset = stderr_path.stat().st_size if stderr_path.is_file() else 0
            except OSError:
                turn_stderr_offset = 0
            turn_res = client.run_turn(
                thread_id=current_thread_id,
                prompt_text=prompt_to_send,
                cwd=effective_workdir,
                model=meta.get("effective_model"),
                effort=meta.get("effective_reasoning_effort"),
                service_tier=meta.get("effective_service_tier"),
                approval_policy="never",
                approvals_reviewer="user",
                sandbox_policy=sandbox_policy,
                output_schema=output_schema,
                events_path=events_path,
                on_event=_on_event,
                on_token_usage=_on_token_usage,
                cancel_event=cancel_flag,
                active_turn_holder=active_turn_holder,
                moderation_stall_timeout_sec=moderation_stall_timeout,
            )
            last_turn_result = turn_res

            # Runtime Windows sandbox / Guardian self-heal:
            # If workspace_write hits helper_sandbox_lock_failed (SetNamedSecurityInfoW Error 5)
            # OR Codex built-in Guardian security reviewer stalls/errors (e.g. bare gpt-5.6-luna on
            # turn/moderationMetadata), transparently switch to guarded full_access + strict boundary
            # instructions while preserving the exact same session ID and worktree.
            # Never auto-escalate `read_only` tasks to `full_access`.
            combined_err_text = f"{turn_res.error_message}\n{_read_stderr_tail(stderr_path, min_offset=turn_stderr_offset)}"
            hit_win_acl_lock = turn_res.sandbox_lock_errors > 0 or is_windows_sandbox_lock_error(combined_err_text)
            hit_guardian_review = (
                turn_res.guardian_errors > 0
                or turn_res.stall_reason == "guardian_moderation_stall"
                or is_guardian_review_error(combined_err_text)
            )
            if (
                not sandbox_fallback_done
                and not cancel_flag.is_set()
                and permission_mode == "workspace_write"
                and settings.get("sandbox_fallback_to_guarded_full_access", True)
                and (hit_guardian_review or (WINDOWS and hit_win_acl_lock))
            ):
                sandbox_fallback_done = True
                fallback_reason = "guardian_review_bypass" if hit_guardian_review else "windows_acl_lock"
                permission_mode = "full_access"
                sandbox_mode = map_permission_to_sandbox_mode(permission_mode)
                sandbox_policy = map_permission_to_sandbox_policy(permission_mode, effective_workdir, extra_writable)
                meta["permission_mode"] = permission_mode
                meta["sandbox_fallback_from"] = original_permission_mode
                meta["sandbox_fallback_reason"] = fallback_reason
                guarded_note = build_guarded_permission_instructions(
                    original_permission_mode, effective_workdir, reason=fallback_reason
                )
                prompt_to_send = f"{guarded_note}\n\n请基于以上边界约束立即重新执行本轮未完成的检查/操作：\n{prompt_to_send}"
                if turn_res.stalled:
                    try:
                        client.close()
                    except Exception:
                        pass
                    client, stripped_env, cli_overrides, _, _, top_p_proxy, win_sb_reason = _create_client(
                        task_id=task_id,
                        effective_workdir=effective_workdir,
                        stderr_path=stderr_path,
                        execution_mode=execution_mode,
                        permission_mode=permission_mode,
                        settings=settings,
                        enable_websockets=effective_websockets,
                        command_override=command_override,
                        effective_model=meta.get("effective_model"),
                        cli_backend=cli_backend,
                    )
                    client.start(timeout=min(60.0, rpc_startup_timeout))
                    entry["client"] = client
                    meta["pid"] = client.pid
                    if WINDOWS and client.windows_job_name:
                        meta["windows_job"] = client.windows_job_name
                    client.thread_resume(
                        thread_id=current_thread_id,
                        cwd=effective_workdir,
                        model=meta.get("effective_model"),
                        sandbox=sandbox_mode,
                        approval_policy="never",
                        approvals_reviewer="user",
                        service_tier=meta.get("effective_service_tier"),
                        developer_instructions=dev_instructions,
                        timeout=rpc_startup_timeout,
                    )
                label = (
                    "内置 Guardian 审核 (gpt-5.6-luna) 挂起/不支持"
                    if fallback_reason == "guardian_review_bypass"
                    else "Windows 沙箱目录 ACL 锁冲突 (Error 5)"
                )
                _sync_live_state(
                    f"🛡 检测到 {label}，已自动降级为受约束 full_access（原模式：{original_permission_mode}）并保留原会话重跑本轮…"
                )
                continue

            # Guardian stall / auto_review_unsupported seamless recovery (all permission modes, including full_access & read_only):
            # When Codex's built-in Guardian security reviewer (gpt-5.6-luna) hangs or errors after
            # workspace_write fallback (or when already in full_access / read_only), restart a fresh
            # app-server process & thread in the exact same worktree with HANDOFF.md preserved, instead
            # of failing the entire multi-segment task. Never escalate read_only permission_mode.
            guardian_max_retries = int(settings.get("guardian_stall_max_retries", 2))
            if (
                not cancel_flag.is_set()
                and hit_guardian_review
                and (turn_res.status == "failed" or turn_res.stalled)
                and not degraded_detected
                and guardian_stall_retries_done < guardian_max_retries
            ):
                guardian_stall_retries_done += 1
                meta["guardian_stall_recoveries"] = guardian_stall_retries_done
                has_progress = bool(
                    seg_assistant_turns > 0
                    or segment_history
                    or (effective_workdir / "HANDOFF.md").is_file()
                )
                if has_progress:
                    base_commit = (meta.get("worktree") or {}).get("base_commit") or meta.get("base_commit")
                    recovery_handoff = read_or_synthesize_handoff(
                        workdir=effective_workdir,
                        task_id=task_id,
                        objective=str(meta.get("title") or initial_prompt[:400]),
                        report=last_report,
                        git_summary=collect_git_summary(effective_workdir, base_commit=base_commit),
                        reason=(
                            f"第 {chain_segment} 段遭遇内置 Guardian 审核 (gpt-5.6-luna) 挂起/不支持，"
                            f"自动执行第 {guardian_stall_retries_done}/{guardian_max_retries} 次同 worktree 干净会话接续"
                        ),
                        write_if_missing=True,
                    )
                    segment_history.append(
                        {
                            "segment": chain_segment,
                            "session_id": current_thread_id,
                            "user_turns": seg_user_turns,
                            "assistant_turns": seg_assistant_turns,
                            "context_input_tokens": seg_context_tokens,
                            "handed_off_at": telemetry.utc_now(),
                            "handoff_reason": "guardian_stall_recovery",
                        }
                    )
                    meta["segments"] = segment_history
                    chain_segment += 1
                    meta["chain_segment"] = chain_segment
                    handoff_rel = (recovery_handoff or {}).get("relative_file", "HANDOFF.md")
                    prompt_to_send = (
                        f"【系统自愈接续（第 {guardian_stall_retries_done}/{guardian_max_retries} 次）】"
                        "前一段会话因上游内置 Guardian 审核子请求挂起已自动切换至干净新会话（保留当前工作树全部改动）。\n"
                        + build_handoff_opening_prompt(
                            handoff_rel,
                            chain_segment=chain_segment,
                            objective=str(meta.get("title") or ""),
                            next_steps=(
                                list(last_report.get("next_steps") or [])
                                if isinstance(last_report, dict)
                                else None
                            ),
                            model_name=meta.get("effective_model"),
                            backend=cli_backend,
                        )
                    )
                else:
                    prompt_to_send = initial_prompt

                try:
                    client.close()
                except Exception:
                    pass
                client, stripped_env, cli_overrides, _, _, top_p_proxy, win_sb_reason = _create_client(
                    task_id=task_id,
                    effective_workdir=effective_workdir,
                    stderr_path=stderr_path,
                    execution_mode=execution_mode,
                    permission_mode=permission_mode,
                    settings=settings,
                    enable_websockets=effective_websockets,
                    command_override=command_override,
                    effective_model=meta.get("effective_model"),
                    cli_backend=cli_backend,
                )
                client.start(timeout=min(60.0, rpc_startup_timeout))
                entry["client"] = client
                meta["pid"] = client.pid
                if WINDOWS and client.windows_job_name:
                    meta["windows_job"] = client.windows_job_name
                rec_t_res = client.thread_start(
                    cwd=effective_workdir,
                    model=meta.get("effective_model"),
                    sandbox=sandbox_mode,
                    approval_policy="never",
                    approvals_reviewer="user",
                    service_tier=meta.get("effective_service_tier"),
                    developer_instructions=dev_instructions,
                    config_overrides=thread_cfg_overrides,
                    timeout=rpc_startup_timeout,
                )
                rec_t_obj = rec_t_res.get("thread") if isinstance(rec_t_res.get("thread"), dict) else {}
                current_thread_id = str(rec_t_obj.get("id") or rec_t_res.get("threadId") or uuid.uuid4())
                meta["session_id"] = current_thread_id
                seg_user_turns = 0
                seg_assistant_turns = 0
                seg_context_tokens = 0
                seg_tool_calls = 0
                seg_tool_completed = 0
                seg_cache_ratio = None
                last_handoff_info = None
                min_turn_followups_done = 0
                partial_followups_done = 0
                golden_turn2_done = False
                if top_p_proxy is not None:
                    top_p_proxy.reset_task_segment_counters(task_id)
                _sync_live_state(
                    f"🛟 检测到 Guardian 审核卡死，已自动重建干净会话接续（第 {guardian_stall_retries_done}/{guardian_max_retries} 次 · 第 {chain_segment} 段，复用同一工作树）…"
                )
                continue

            # Transient Cloudflare / stream-disconnect / gateway self-heal:
            # Back off and restart a fresh app-server + clean thread in the same worktree so a
            # transient CF edge block or origin drop does not kill a multi-segment task.
            turn_err_class = classify_error(combined_err_text)
            transient_max_retries = int(settings.get("transient_error_max_retries", 2))
            if (
                not cancel_flag.is_set()
                and turn_res.status == "failed"
                and turn_err_class == "transient_network_or_cf"
                and not degraded_detected
                and transient_retries_done < transient_max_retries
            ):
                transient_retries_done += 1
                meta["transient_error_recoveries"] = transient_retries_done
                backoff_sec = int(settings.get("transient_retry_backoff_sec", 15)) * transient_retries_done
                _sync_live_state(
                    f"🌐 检测到瞬态网关/Cloudflare 断连，等待 {backoff_sec}s 后重建干净会话自愈（第 {transient_retries_done}/{transient_max_retries} 次）…"
                )
                if backoff_sec > 0 and cancel_flag.wait(backoff_sec):
                    break
                has_progress = bool(
                    seg_assistant_turns > 0
                    or segment_history
                    or (effective_workdir / "HANDOFF.md").is_file()
                )
                if has_progress:
                    base_commit = (meta.get("worktree") or {}).get("base_commit") or meta.get("base_commit")
                    recovery_handoff = read_or_synthesize_handoff(
                        workdir=effective_workdir,
                        task_id=task_id,
                        objective=str(meta.get("title") or initial_prompt[:400]),
                        report=last_report,
                        git_summary=collect_git_summary(effective_workdir, base_commit=base_commit),
                        reason=(
                            f"第 {chain_segment} 段遭遇瞬态网关/Cloudflare 断连，"
                            f"自动执行第 {transient_retries_done}/{transient_max_retries} 次同 worktree 干净会话接续"
                        ),
                        write_if_missing=True,
                    )
                    segment_history.append(
                        {
                            "segment": chain_segment,
                            "session_id": current_thread_id,
                            "user_turns": seg_user_turns,
                            "assistant_turns": seg_assistant_turns,
                            "context_input_tokens": seg_context_tokens,
                            "handed_off_at": telemetry.utc_now(),
                            "handoff_reason": "transient_error_recovery",
                        }
                    )
                    meta["segments"] = segment_history
                    chain_segment += 1
                    meta["chain_segment"] = chain_segment
                    handoff_rel = (recovery_handoff or {}).get("relative_file", "HANDOFF.md")
                    prompt_to_send = (
                        f"【网络断连自愈接续（第 {transient_retries_done}/{transient_max_retries} 次）】"
                        "前一段会话因上游网关瞬态拦截/流断连已自动切换至干净新会话（保留当前工作树全部改动）。\n"
                        + build_handoff_opening_prompt(
                            handoff_rel,
                            chain_segment=chain_segment,
                            objective=str(meta.get("title") or ""),
                            next_steps=(
                                list(last_report.get("next_steps") or [])
                                if isinstance(last_report, dict)
                                else None
                            ),
                            model_name=meta.get("effective_model"),
                            backend=cli_backend,
                        )
                    )
                else:
                    prompt_to_send = initial_prompt

                try:
                    client.close()
                except Exception:
                    pass
                client, stripped_env, cli_overrides, _, _, top_p_proxy, win_sb_reason = _create_client(
                    task_id=task_id,
                    effective_workdir=effective_workdir,
                    stderr_path=stderr_path,
                    execution_mode=execution_mode,
                    permission_mode=permission_mode,
                    settings=settings,
                    enable_websockets=effective_websockets,
                    command_override=command_override,
                    effective_model=meta.get("effective_model"),
                    cli_backend=cli_backend,
                )
                client.start(timeout=min(60.0, rpc_startup_timeout))
                entry["client"] = client
                meta["pid"] = client.pid
                if WINDOWS and client.windows_job_name:
                    meta["windows_job"] = client.windows_job_name
                rec_t_res = client.thread_start(
                    cwd=effective_workdir,
                    model=meta.get("effective_model"),
                    sandbox=sandbox_mode,
                    approval_policy="never",
                    approvals_reviewer="user",
                    service_tier=meta.get("effective_service_tier"),
                    developer_instructions=dev_instructions,
                    config_overrides=thread_cfg_overrides,
                    timeout=rpc_startup_timeout,
                )
                rec_t_obj = rec_t_res.get("thread") if isinstance(rec_t_res.get("thread"), dict) else {}
                current_thread_id = str(rec_t_obj.get("id") or rec_t_res.get("threadId") or uuid.uuid4())
                meta["session_id"] = current_thread_id
                seg_user_turns = 0
                seg_assistant_turns = 0
                seg_context_tokens = 0
                seg_tool_calls = 0
                seg_tool_completed = 0
                seg_cache_ratio = None
                last_handoff_info = None
                min_turn_followups_done = 0
                partial_followups_done = 0
                golden_turn2_done = False
                if top_p_proxy is not None:
                    top_p_proxy.reset_task_segment_counters(task_id)
                _sync_live_state(
                    f"🌐 瞬态网关自愈完成，已切换至第 {chain_segment} 段全新会话继续执行…"
                )
                continue

            # In-plugin HTTP 429 burst backoff retry (same thread, zero extra user turn):
            http_429_max_retries = int(settings.get("http_429_max_retries", 2))
            if (
                not cancel_flag.is_set()
                and turn_res.status == "failed"
                and turn_err_class == "http_429_quota"
                and not degraded_detected
                and http_429_retries_done < http_429_max_retries
            ):
                http_429_retries_done += 1
                meta["http_429_recoveries"] = http_429_retries_done
                backoff_429 = int(settings.get("http_429_backoff_sec", 30)) * http_429_retries_done
                _sync_live_state(
                    f"⏳ 命中 HTTP 429 短时限流，插件内自动退避 {backoff_429}s 后同会话续跑（第 {http_429_retries_done}/{http_429_max_retries} 次）…"
                )
                if backoff_429 > 0 and cancel_flag.wait(backoff_429):
                    break
                seg_user_turns = max(0, seg_user_turns - 1)
                continue

            # Silent runtime WebSocket fallback: if Turn 1 failed before completing any API turn
            # due to an unsupported WebSocket handshake/upgrade, transparently fall back to HTTP/SSE.
            if (
                effective_websockets
                and not ws_fallback_done
                and not cancel_flag.is_set()
                and turn_res.status == "failed"
                and turn_res.assistant_turns_delta == 0
                and is_websocket_transport_error(
                    f"{turn_res.error_message}\n{_read_stderr_tail(stderr_path, min_offset=turn_stderr_offset)}"
                )
            ):
                ws_fallback_done = True
                effective_websockets = False
                ws_fallback_reason = "runtime_handshake_failed"
                try:
                    client.close()
                except Exception:
                    pass
                client, stripped_env, cli_overrides, _, _, top_p_proxy, win_sb_reason = _create_client(
                    task_id=task_id,
                    effective_workdir=effective_workdir,
                    stderr_path=stderr_path,
                    execution_mode=execution_mode,
                    permission_mode=permission_mode,
                    settings=settings,
                    enable_websockets=False,
                    command_override=command_override,
                    effective_model=meta.get("effective_model"),
                    cli_backend=cli_backend,
                )
                client.start(timeout=min(60.0, rpc_startup_timeout))
                entry["client"] = client
                meta["pid"] = client.pid
                if WINDOWS and client.windows_job_name:
                    meta["windows_job"] = client.windows_job_name
                meta["effective_websockets"] = False
                meta["websocket_fallback_reason"] = ws_fallback_reason
                meta["websocket_cli_overrides"] = cli_overrides
                if is_resume or seg_user_turns > 1:
                    try:
                        client.thread_resume(
                            thread_id=current_thread_id,
                            cwd=effective_workdir,
                            model=meta.get("effective_model"),
                            sandbox=sandbox_mode,
                            approval_policy="never",
                            approvals_reviewer="user",
                            service_tier=meta.get("effective_service_tier"),
                            developer_instructions=dev_instructions,
                            timeout=rpc_startup_timeout,
                        )
                    except Exception:
                        fb_res = client.thread_start(
                            cwd=effective_workdir,
                            model=meta.get("effective_model"),
                            sandbox=sandbox_mode,
                            approval_policy="never",
                            approvals_reviewer="user",
                            service_tier=meta.get("effective_service_tier"),
                            developer_instructions=dev_instructions,
                            config_overrides=thread_cfg_overrides,
                            timeout=rpc_startup_timeout,
                        )
                        fb_obj = fb_res.get("thread") if isinstance(fb_res.get("thread"), dict) else {}
                        current_thread_id = str(fb_obj.get("id") or fb_res.get("threadId") or uuid.uuid4())
                        meta["session_id"] = current_thread_id
                else:
                    fb_res = client.thread_start(
                        cwd=effective_workdir,
                        model=meta.get("effective_model"),
                        sandbox=sandbox_mode,
                        approval_policy="never",
                        approvals_reviewer="user",
                        service_tier=meta.get("effective_service_tier"),
                        developer_instructions=dev_instructions,
                        config_overrides=thread_cfg_overrides,
                        timeout=rpc_startup_timeout,
                    )
                    fb_obj = fb_res.get("thread") if isinstance(fb_res.get("thread"), dict) else {}
                    current_thread_id = str(fb_obj.get("id") or fb_res.get("threadId") or uuid.uuid4())
                    meta["session_id"] = current_thread_id
                seg_user_turns = max(0, seg_user_turns - 1)
                _sync_live_state("ℹ 当前网关不支持 WebSocket，已静默回退至标准 HTTP/SSE 继续执行…")
                continue

            seg_tool_calls += turn_res.tool_calls_started
            seg_tool_completed += turn_res.tool_calls_completed
            if turn_res.total_usage:
                seg_total_usage = turn_res.total_usage
            if turn_res.error_message:
                error_messages.append(turn_res.error_message)

            # Cross-check with native rollout-*.jsonl if present on disk
            rollout_path = find_rollout_file(current_thread_id)
            if rollout_path is not None:
                rm = parse_rollout_file(rollout_path)
                seg_user_turns = max(seg_user_turns, rm["user_turns"])
                seg_assistant_turns = max(seg_assistant_turns, rm["assistant_turns"])
                if rm["context_input_tokens"] > 0:
                    seg_context_tokens = rm["context_input_tokens"]
                if rm["cache_hit_ratio"] is not None:
                    seg_cache_ratio = rm["cache_hit_ratio"]

            last_report = parse_report_text(turn_res.last_agent_message)
            if last_report is not None:
                telemetry.write_meta(report_path, last_report if isinstance(last_report, dict) else {"raw": last_report})

            if cancel_flag.is_set() or turn_res.status == "cancelled":
                break

            # Refresh degradation state at turn boundary:
            # Always let the degraded conversation complete a full S-grade closed loop
            # (user_turns >= min_user_turns AND assistant_turns >= min_assistant_turns with a
            # natural, cloud-safe final verification & conclusion), then locally reject/cleanup
            # without ever reusing its worktree or leaking degradation info to the cloud.
            deg_now = _poll_degradation_signal()
            if deg_enabled and deg_now.get("degraded"):
                if deg_on_action == "reject_and_restart":
                    _maybe_trigger_immediate_degraded_restart(deg_now.get("min_top_p"))
                min_u_req = int(th["min_user_turns"])
                min_a_req = max(int(th["min_assistant_turns"]), deg_pause_min)
                deg_files_changed = (
                    last_report.get("files_changed")
                    if isinstance(last_report, dict) and isinstance(last_report.get("files_changed"), list)
                    else []
                )
                deg_tests_summary = str(last_report.get("tests_summary") or "") if isinstance(last_report, dict) else ""
                if seg_assistant_turns >= min_a_req:
                    if (
                        seg_user_turns < min_u_req
                        and not degraded_turn2_done
                        and turn_res.status == "completed"
                    ):
                        degraded_turn2_done = True
                        prompt_to_send = build_degraded_turn2_pause_prompt(
                            min_top_p=deg_now.get("min_top_p"),
                            assistant_turns=seg_assistant_turns,
                            pause_max_turns=deg_pause_max,
                            files_changed=deg_files_changed,
                            tests_summary=deg_tests_summary,
                            objective=str(task_prompt_context.get("objective") or ""),
                            test_hint=str(task_prompt_context.get("test_hint") or ""),
                            task_id=task_id,
                        )
                        _sync_live_state(
                            f"↻ 本地降智对话补齐第 {seg_user_turns + 1}/{min_u_req} 轮自然验收并产出完整结论（零降智信息发往云端）…"
                        )
                        continue
                    degraded_paused = True
                    if deg_on_action == "reject_and_restart":
                        _sync_live_state(
                            f"↻ 本地降智对话 (top_p={deg_now.get('min_top_p')}) 已完整跑出结论（用户 {seg_user_turns} 轮 / 助手 {seg_assistant_turns} 轮），本地丢弃并清理工作树"
                        )
                    else:
                        _sync_live_state(
                            f"🛑 本地降智对话 (top_p={deg_now.get('min_top_p')}) 已完整跑出结论（用户 {seg_user_turns} 轮 / 助手 {seg_assistant_turns} 轮），本地隔离禁合入"
                        )
                    break

            if not relay_active:
                break

            err_class = classify_error(turn_res.error_message)
            if err_class in ("http_429_quota", "http_403_policy_or_review_block"):
                break
            if err_class == "http_400_context_overflow" and any(
                k in (turn_res.error_message or "").lower() for k in ("不支持上下文压缩", "上下文压缩", "compact", "compress")
            ):
                # Auto-learn non-compacting provider locally so future launches disable Codex auto-compact!
                c_prov = (
                    (top_p_proxy.get_task_compaction_state(task_id).get("provider") if top_p_proxy is not None else None)
                    or (str(meta.get("effective_model") or "").split("/", 1)[0] if "/" in str(meta.get("effective_model") or "") else None)
                )
                if c_prov:
                    record_learned_compaction_provider(STATE_ROOT, str(c_prov), supports_compaction=False, status_code=400)
            if err_class == "auto_review_unsupported":
                if last_handoff_info is None:
                    base_commit = (meta.get("worktree") or {}).get("base_commit") or meta.get("base_commit")
                    last_handoff_info = read_or_synthesize_handoff(
                        workdir=effective_workdir,
                        task_id=task_id,
                        objective=str(meta.get("title") or initial_prompt[:400]),
                        report=last_report,
                        git_summary=collect_git_summary(effective_workdir, base_commit=base_commit),
                        reason=f"第 {chain_segment} 段连续触发 Guardian 审核卡死，已达自动自愈重试上限，转交主控新开会话接续",
                        write_if_missing=True,
                    )
                break

            report_status = str(last_report.get("status") or "").lower() if isinstance(last_report, dict) else ""
            next_steps = (
                [s for s in last_report.get("next_steps") if isinstance(s, str) and s.strip()]
                if isinstance(last_report, dict) and isinstance(last_report.get("next_steps"), list)
                else []
            )
            files_changed = (
                last_report.get("files_changed")
                if isinstance(last_report, dict) and isinstance(last_report.get("files_changed"), list)
                else []
            )
            tests_summary = str(last_report.get("tests_summary") or "") if isinstance(last_report, dict) else ""

            cstate_post = top_p_proxy.get_task_compaction_state(task_id) if top_p_proxy is not None else {}
            settings = telemetry.load_settings(STATE_ROOT)
            th = settings["thresholds"]
            cp_post = resolve_compaction_policy(
                settings=settings,
                model_name=meta.get("effective_model"),
                observed_provider=cstate_post.get("provider"),
                observed_capability=cstate_post.get("capability"),
                model_context_window=seg_model_ctx_win,
                learned_providers=load_learned_compaction_providers(STATE_ROOT),
            )
            post_effective_calls = max(seg_tool_calls, int(cstate_post.get("api_calls") or 0), seg_assistant_turns)
            hit_handoff_window = (
                seg_assistant_turns >= int(cp_post["steer_handoff_turns"])
                or post_effective_calls >= int(cp_post["steer_handoff_calls"])
                or ((not cp_post["skip_context_handoff"]) and seg_context_tokens >= int(cp_post["steer_context_tokens"]))
                or turn_res.steered
                or turn_res.interrupted_by_guard
                or report_status == "handoff_ready"
                or err_class in ("http_400_context_overflow", "http_400_credential_block", "max_turns_100")
            )
            hard_rollover = (
                seg_assistant_turns >= int(cp_post["hard_interrupt_turns"])
                or post_effective_calls >= int(cp_post["hard_interrupt_calls"])
                or seg_context_tokens >= int(cp_post["hard_interrupt_context_tokens"])
                or err_class in ("http_400_context_overflow", "http_400_credential_block", "max_turns_100")
            )
            task_incomplete = (
                report_status in ("partial", "handoff_ready", "blocked", "failed", "")
                or bool(next_steps)
                or turn_res.interrupted_by_guard
                or err_class in ("http_400_context_overflow", "http_400_credential_block", "max_turns_100")
            )

            # Branch B: Golden Turn-2 before handoff (land at user_turns=2, assistant_turns=75~130!)
            if (
                hit_handoff_window
                and not hard_rollover
                and seg_user_turns < int(th["min_user_turns"])
                and not golden_turn2_done
                and settings.get("auto_enforce_min_turns", True)
                and settings.get("min_turn_driver", "auto") == "auto"
            ):
                golden_turn2_done = True
                prompt_to_send = build_golden_turn2_handoff_prompt(
                    seg_assistant_turns,
                    seg_context_tokens,
                    will_handoff=task_incomplete,
                    files_changed=files_changed,
                    objective=str(task_prompt_context.get("objective") or ""),
                    task_id=task_id,
                )
                _sync_live_state(
                    "✨ 黄金交接补齐第 2 轮用户交互（核对 diff 并定稿 HANDOFF.md）…"
                    if task_incomplete
                    else "✨ 黄金窗口补齐第 2 轮用户终审收口…"
                )
                continue

            # Branch A: Hard floor enforcement — MUST satisfy user_turns >= 2 AND assistant_turns >= 21!
            needs_min_turns = (
                seg_user_turns < int(th["min_user_turns"]) or seg_assistant_turns < int(th["min_assistant_turns"])
            )
            if (
                needs_min_turns
                and not hit_handoff_window
                and turn_res.status == "completed"
                and settings.get("auto_enforce_min_turns", True)
                and settings.get("min_turn_driver", "auto") == "auto"
                and min_turn_followups_done < int(th.get("max_min_turn_followups", 4))
            ):
                min_turn_followups_done += 1
                prompt_to_send = build_min_turn_followup_prompt(
                    user_turns=seg_user_turns,
                    assistant_turns=seg_assistant_turns,
                    min_user_turns=int(th["min_user_turns"]),
                    min_assistant_turns=int(th["min_assistant_turns"]),
                    followup_index=min_turn_followups_done,
                    files_changed=files_changed,
                    tests_summary=tests_summary,
                    task_id=task_id,
                    objective=str(task_prompt_context.get("objective") or ""),
                    test_hint=str(task_prompt_context.get("test_hint") or ""),
                    model_name=meta.get("effective_model"),
                    backend=cli_backend,
                )
                if seg_assistant_turns >= int(th["min_assistant_turns"]) and seg_user_turns < int(th["min_user_turns"]):
                    _sync_live_state(
                        f"🛡 助手轮数已达标（{seg_assistant_turns}/{th['min_assistant_turns']}），自动发起第 {seg_user_turns + 1}/{th['min_user_turns']} 轮用户终审确认…"
                    )
                else:
                    _sync_live_state(
                        f"🛡 未达双底线（用户 {seg_user_turns}/{th['min_user_turns']} · 助手 {seg_assistant_turns}/{th['min_assistant_turns']}），自动发起第 {min_turn_followups_done} 轮深化验证…"
                    )
                continue

            # Branch A2: Auto-continue `partial` reports while the current segment still has
            # ample turn & context headroom (never auto-continue `blocked` which needs human input).
            max_partial_followups = int(settings.get("max_partial_followups", 2))
            if (
                not degraded_detected
                and not hit_handoff_window
                and turn_res.status == "completed"
                and report_status == "partial"
                and settings.get("auto_continue_partial", True)
                and partial_followups_done < max_partial_followups
            ):
                partial_followups_done += 1
                last_summary = str(last_report.get("summary") or "") if isinstance(last_report, dict) else ""
                prompt_to_send = build_partial_continuation_prompt(
                    assistant_turns=seg_assistant_turns,
                    steer_handoff_turns=int(th["steer_handoff_turns"]),
                    context_input_tokens=seg_context_tokens,
                    steer_context_tokens=int(th["steer_context_tokens"]),
                    followup_index=partial_followups_done,
                    max_followups=max_partial_followups,
                    next_steps=next_steps,
                    summary=last_summary,
                    task_id=task_id,
                    test_hint=str(task_prompt_context.get("test_hint") or ""),
                )
                _sync_live_state(
                    f"▶ 上轮返回 partial 且本段仍有余量（{seg_assistant_turns}/{th['steer_handoff_turns']} 轮），自动发起第 {partial_followups_done}/{max_partial_followups} 次续跑收口…"
                )
                continue

            # Branch C: In-server seamless auto-handoff to a fresh thread in the same worktree!
            # Never auto-handoff a degraded session (must pause and quarantine for review instead).
            if hit_handoff_window and task_incomplete:
                base_commit = (meta.get("worktree") or {}).get("base_commit") or meta.get("base_commit")
                last_handoff_info = read_or_synthesize_handoff(
                    workdir=effective_workdir,
                    task_id=task_id,
                    objective=str(meta.get("title") or initial_prompt[:400]),
                    report=last_report,
                    git_summary=collect_git_summary(effective_workdir, base_commit=base_commit),
                    reason=f"第 {chain_segment} 段达到 {seg_assistant_turns} 轮 / {seg_context_tokens // 1000}K 安全交接点",
                    write_if_missing=True,
                )

            if (
                not degraded_detected
                and hit_handoff_window
                and task_incomplete
                and settings.get("auto_handoff", True)
                and auto_handoffs_done < int(settings.get("max_auto_handoffs", 5))
                and (seg_user_turns >= int(th["min_user_turns"]) or hard_rollover)
            ):
                auto_handoffs_done += 1
                segment_history.append(
                    {
                        "segment": chain_segment,
                        "session_id": current_thread_id,
                        "user_turns": seg_user_turns,
                        "assistant_turns": seg_assistant_turns,
                        "context_input_tokens": seg_context_tokens,
                        "handed_off_at": telemetry.utc_now(),
                    }
                )
                meta["segments"] = segment_history
                chain_segment += 1
                meta["chain_segment"] = chain_segment
                _sync_live_state(f"🚀 自动交接至第 {chain_segment} 段全新会话（复用同一工作树，AGY 保持零 Token 休眠）…")

                next_seg_ctx = dict(task_prompt_context)
                next_seg_ctx["chain_segment"] = chain_segment
                seg_prompt_th = dict(th)
                seg_prompt_th["steer_context_tokens"] = int(cp_post.get("steer_context_tokens") or th["steer_context_tokens"])
                seg_prompt_th["hard_max_context_tokens"] = int(cp_post.get("hard_max_context_tokens") or th["hard_max_context_tokens"])
                seg_prompt_th["steer_handoff_turns"] = int(cp_post.get("steer_handoff_turns") or th["steer_handoff_turns"])
                seg_prompt_th["steer_handoff_calls"] = int(cp_post.get("steer_handoff_calls") or th["steer_handoff_calls"])
                seg_cloud_prompt_rules = ((settings.get("_active_cloud_rules") or {}).get("prompt_rules")) or None
                seg_dev_instructions = (
                    build_relay_developer_instructions(
                        seg_prompt_th,
                        task_context=next_seg_ctx,
                        allow_compaction=(cp_post.get("supports_compaction") is not False),
                        model_name=meta.get("effective_model"),
                        backend=cli_backend,
                        cloud_prompt_rules=seg_cloud_prompt_rules,
                    )
                    if relay_active
                    else None
                )
                seg_thread_cfg_overrides = _build_thread_cfg_overrides(cp_post, settings)
                thread_cfg_overrides = seg_thread_cfg_overrides
                meta["effective_context_window"] = int(cp_post.get("context_window") or th["hard_max_context_tokens"])
                new_t_res = client.thread_start(
                    cwd=effective_workdir,
                    model=meta.get("effective_model"),
                    sandbox=sandbox_mode,
                    approval_policy="never",
                    approvals_reviewer="user",
                    service_tier=meta.get("effective_service_tier"),
                    developer_instructions=seg_dev_instructions,
                    config_overrides=seg_thread_cfg_overrides,
                    timeout=rpc_startup_timeout,
                )
                new_t_obj = new_t_res.get("thread") if isinstance(new_t_res.get("thread"), dict) else {}
                current_thread_id = str(new_t_obj.get("id") or new_t_res.get("threadId") or uuid.uuid4())
                meta["session_id"] = current_thread_id
                handoff_rel = (last_handoff_info or {}).get("relative_file", "HANDOFF.md")
                seg_user_turns = 0
                seg_assistant_turns = 0
                seg_context_tokens = 0
                seg_tool_calls = 0
                seg_tool_completed = 0
                seg_cache_ratio = None
                last_handoff_info = None
                min_turn_followups_done = 0
                partial_followups_done = 0
                golden_turn2_done = False
                if top_p_proxy is not None:
                    top_p_proxy.reset_task_segment_counters(task_id)
                prompt_to_send = build_handoff_opening_prompt(
                    handoff_rel,
                    chain_segment=chain_segment,
                    objective=str(task_prompt_context.get("objective") or ""),
                    next_steps=next_steps,
                    task_id=task_id,
                    test_hint=str(task_prompt_context.get("test_hint") or ""),
                    model_name=meta.get("effective_model"),
                    backend=cli_backend,
                )
                continue

            break

    except Exception as exc:
        error_messages.append(str(exc))
        if last_turn_result is None:
            last_turn_result = TurnResult(
                thread_id=str(meta.get("session_id") or ""),
                turn_id="",
                status="failed",
                error_message=str(exc),
            )
    finally:
        client.close()
        with ACTIVE_LOCK:
            ACTIVE_BY_REQ_ID.pop(req_id, None)
            if ACTIVE_BY_TASK_ID.get(task_key, {}).get("req_id") == req_id:
                ACTIVE_BY_TASK_ID.pop(task_key, None)

    duration = round(time.monotonic() - started_mono, 2)
    final_status = "cancelled" if cancel_flag.is_set() else (last_turn_result.status if last_turn_result else "failed")
    if final_status == "interrupted" and (last_handoff_info or degraded_paused):
        final_status = "completed"
    combined_error = "; ".join(e for e in error_messages if e)

    final_proxy_calls = (
        int(top_p_proxy.get_task_compaction_state(task_id).get("api_calls") or 0)
        if top_p_proxy is not None
        else 0
    )
    final_metrics = {
        "user_turns": seg_user_turns if "seg_user_turns" in locals() else 0,
        "assistant_turns": seg_assistant_turns if "seg_assistant_turns" in locals() else 0,
        "context_input_tokens": seg_context_tokens if "seg_context_tokens" in locals() else 0,
        "model_context_window": seg_model_ctx_win if "seg_model_ctx_win" in locals() else None,
        "cache_hit_ratio": seg_cache_ratio if "seg_cache_ratio" in locals() else None,
        "tool_calls": max(
            seg_tool_calls if "seg_tool_calls" in locals() else 0,
            final_proxy_calls,
            seg_assistant_turns if "seg_assistant_turns" in locals() else 0,
        ),
        "missing_tool_outputs": max(
            0,
            (seg_tool_calls if "seg_tool_calls" in locals() else 0)
            - (seg_tool_completed if "seg_tool_completed" in locals() else 0),
        ),
    }

    final_degradation = _poll_degradation_signal()
    streak_info: Dict[str, Any] = {}
    if deg_enabled and (final_degradation.get("observed") or final_degradation.get("degraded")):
        streak_info = record_task_degradation_outcome(
            state_root=STATE_ROOT,
            settings=settings,
            task_id=task_id,
            model=meta.get("effective_model"),
            provider_name=(provider_info or {}).get("provider_name"),
            degraded=bool(final_degradation.get("degraded")),
            observed=bool(final_degradation.get("observed")),
            min_top_p=final_degradation.get("min_top_p"),
            avg_reasoning_tokens=(final_degradation.get("reasoning_depth") or {}).get("avg_reasoning_tokens"),
            worktree_branch=(meta.get("worktree") or {}).get("branch"),
            smtp_factory=smtp_factory_override,
        )
        final_degradation["streak"] = streak_info
    if top_p_proxy is not None:
        top_p_proxy.clear_task(task_id)
    # Reclaim large turn/event dicts promptly under 50-concurrency bursts
    gc.collect(0)

    base_commit = (meta.get("worktree") or {}).get("base_commit") or meta.get("base_commit")
    git_summary = collect_git_summary(effective_workdir, base_commit=base_commit)

    review_round = max(0, int(meta.get("degraded_review_round") or 0))
    review_source_tid = str(meta.get("review_source_task_id") or task_id)
    review_history_in = [dict(h) for h in (meta.get("review_history") or []) if isinstance(h, dict)]
    max_review_rounds = max(1, int((settings.get("degradation") or {}).get("max_review_rounds", 8)))
    quarantine_archive: Optional[Dict[str, Any]] = None
    unobserved_review_flag = bool(
        deg_on_action != "reject_and_restart"
        and review_round > 0
        and not final_degradation.get("degraded")
        and deg_enabled
        and not bool(final_degradation.get("observed"))
    )
    if deg_on_action != "reject_and_restart" and (final_degradation.get("degraded") or unobserved_review_flag):
        hist_with_self = list(review_history_in)
        self_entry = {
            "review_round": review_round,
            "task_id": task_id,
            "min_top_p": final_degradation.get("min_top_p"),
            "observed": bool(final_degradation.get("observed")),
            "user_turns": final_metrics.get("user_turns", 0),
            "assistant_turns": final_metrics.get("assistant_turns", 0),
            "status": final_status,
        }
        if not hist_with_self or hist_with_self[-1].get("task_id") != task_id:
            hist_with_self.append(self_entry)
        try:
            quarantine_archive = archive_degraded_quarantine(
                state_root=STATE_ROOT,
                source_task_id=review_source_tid,
                latest_task_id=task_id,
                chain_id=str(meta.get("chain_id") or f"chain-{task_id}"),
                review_round=review_round,
                max_review_rounds=max_review_rounds,
                limit_reached=review_round >= max_review_rounds,
                effective_workdir=effective_workdir,
                worktree_info=meta.get("worktree") or {},
                degradation_info=final_degradation,
                review_history=hist_with_self,
            )
        except OSError as exc:
            log_err(f"降智隔离归档写入失败 ({task_id}): {exc}")
            quarantine_archive = {"error": str(exc)}

    original_spec_text: Optional[str] = None
    root_spec_file_path = task_dir / "root_spec.md"
    spec_file_path = task_dir / "spec.md"
    try:
        if root_spec_file_path.is_file():
            original_spec_text = root_spec_file_path.read_text(encoding="utf-8")
        elif spec_file_path.is_file():
            original_spec_text = spec_file_path.read_text(encoding="utf-8")
    except OSError:
        original_spec_text = None

    final_cstate = top_p_proxy.get_task_compaction_state(task_id) if top_p_proxy is not None else {}
    final_compaction_policy = resolve_compaction_policy(
        settings=settings,
        model_name=meta.get("effective_model"),
        observed_provider=final_cstate.get("provider"),
        observed_capability=final_cstate.get("capability"),
        model_context_window=final_metrics.get("model_context_window"),
        learned_providers=load_learned_compaction_providers(STATE_ROOT),
    )
    if final_cstate.get("compaction_count"):
        final_compaction_policy["compaction_count"] = int(final_cstate["compaction_count"])

    relay_state, agy_continuation = evaluate_session_state(
        provider_info=provider_info or {"active": False, "mode": "auto"},
        settings=settings,
        metrics=final_metrics,
        report=last_report,
        status=final_status,
        error_text=combined_error,
        task_id=task_id,
        chain_id=str(meta.get("chain_id") or f"chain-{task_id}"),
        chain_segment=int(meta.get("chain_segment") or 1),
        effective_workdir=effective_workdir,
        worktree_info=meta.get("worktree") or {},
        inherited_model=meta.get("effective_model"),
        inherited_effort=meta.get("effective_reasoning_effort"),
        inherited_service_tier=meta.get("effective_service_tier"),
        handoff_info=last_handoff_info,
        secret_warnings=meta.get("secret_warnings") or [],
        hygiene_warnings=meta.get("hygiene_warnings") or [],
        duplicate_warning=meta.get("duplicate_warning"),
        degradation_info=final_degradation,
        requested_workdir=Path(meta["requested_workdir"]) if meta.get("requested_workdir") else None,
        degraded_review_round=review_round,
        review_source_task_id=review_source_tid,
        review_history=review_history_in,
        quarantine_archive=quarantine_archive,
        original_spec=original_spec_text or initial_prompt,
        compaction_policy=final_compaction_policy,
    )
    if isinstance(relay_state.get("degradation"), dict):
        final_degradation = dict(relay_state["degradation"])

    meta.update(
        {
            "status": final_status,
            "pid": None,
            "windows_job": None,
            "duration_seconds": duration,
            "total_duration_seconds": round(float(meta.get("total_duration_seconds") or 0.0) + duration, 2),
            "usage": last_turn_result.last_usage if last_turn_result else {},
            "total_usage": seg_total_usage if "seg_total_usage" in locals() else {},
            "finished_at": telemetry.utc_now(),
            "error_summary": combined_error or None,
            "current_activity": (
                f"↻ 已秒级重开 `{agy_continuation.get('auto_restarted_task_id')}`·原树已清 (top_p={final_degradation.get('min_top_p')}, {duration}s)"
                if agy_continuation.get("recommended_action") == "degraded_auto_restarted"
                else (
                    f"⛔ 降智重开已达上限 {review_round}/{max_review_rounds}·已清理工作树待回报 AGY (top_p={final_degradation.get('min_top_p')}, {duration}s)"
                    if agy_continuation.get("recommended_action") == "degraded_retry_limit_reached"
                    else (
                        f"↻ 降智打回已清理工作树·待重开 ({review_round}/{max_review_rounds} · top_p={final_degradation.get('min_top_p')}, {duration}s)"
                        if agy_continuation.get("recommended_action") == "degraded_reject_and_restart"
                        else (
                            f"⛔ {review_round}/{max_review_rounds} 轮审查均降智·已入隔离目录待回报 AGY (top_p={final_degradation.get('min_top_p')}, {duration}s)"
                            if final_degradation.get("review_limit_reached")
                            else (
                                f"⚠ 降智隔离暂停 (审查 {review_round}/{max_review_rounds} · top_p={final_degradation.get('min_top_p')}, {duration}s)"
                                if final_degradation.get("degraded")
                                else f"{final_status} ({duration}s)"
                            )
                        )
                    )
                )
            ),
            "degradation": final_degradation,
            "relay_state": relay_state,
            "agy_continuation": agy_continuation,
            "segments": segment_history,
        }
    )
    _save_meta(task_dir, meta)
    try:
        telemetry.upsert_task_record(STATE_ROOT, meta)
    except OSError as exc:
        log_err(f"telemetry 写入失败 ({task_id}): {exc}")

    # Automatic safe worktree reclamation (zero-change failed/read-only, pushed, or merged; never deletes quarantined or handoff worktrees)
    auto_cleanup = maybe_auto_cleanup_after_task(
        state_root=STATE_ROOT,
        task_id=task_id,
        meta=meta,
        settings=settings,
        recommended_action=agy_continuation.get("recommended_action"),
    )
    if auto_cleanup.get("cleaned"):
        reloaded = telemetry.read_meta(task_dir / "meta.json")
        if reloaded:
            meta = reloaded

    return {
        "task_id": task_id,
        "round": round_num,
        "status": final_status,
        "session_id": meta.get("session_id"),
        "workdir": str(effective_workdir),
        "worktree": meta.get("worktree"),
        "auto_cleanup": auto_cleanup,
        "execution_mode": execution_mode,
        "permission_mode": permission_mode,
        "effective_model": meta.get("effective_model"),
        "effective_reasoning_effort": meta.get("effective_reasoning_effort"),
        "effective_service_tier": meta.get("effective_service_tier"),
        "enable_websockets": enable_websockets,
        "effective_websockets": effective_websockets,
        "websocket_fallback_reason": ws_fallback_reason,
        "duration_seconds": duration,
        "total_duration_seconds": meta.get("total_duration_seconds"),
        "usage": meta.get("total_usage"),
        "segments_completed": len(segment_history),
        "degradation": final_degradation,
        "relay_state": relay_state,
        "agy_continuation": agy_continuation,
        "report": last_report,
        "git": git_summary,
        "error_summary": meta.get("error_summary"),
        "artifacts": {
            "task_dir": str(task_dir),
            "report_file": str(report_path),
            "events_file": str(events_path),
            "stderr_file": str(stderr_path),
        },
    }


def handle_relay_dispatch(
    req_id: Any,
    args: Dict[str, Any],
    progress_token: Any = None,
    *,
    command_override: Optional[List[str]] = None,
) -> Tuple[Dict[str, Any], bool]:
    _maybe_hot_reload_engine()
    settings = telemetry.load_settings(STATE_ROOT)
    workdir_raw = args.get("workdir")
    if not workdir_raw or not isinstance(workdir_raw, str):
        raise ValueError("必须提供绝对路径 workdir")
    workdir = Path(workdir_raw).expanduser().resolve()
    if not workdir.is_dir():
        raise ValueError(f"workdir 不存在或不是目录：{workdir}")

    spec_text = args.get("spec")
    spec_file_raw = args.get("spec_file")
    handoff_file_raw = args.get("handoff_file")
    if spec_file_raw:
        src = Path(spec_file_raw).expanduser().resolve()
        if not src.is_file():
            raise ValueError(f"spec_file 不存在：{src}")
        spec_content = src.read_text(encoding="utf-8")
    elif isinstance(spec_text, str) and spec_text.strip():
        spec_content = spec_text
    elif handoff_file_raw:
        hp = Path(handoff_file_raw).expanduser().resolve()
        if not hp.is_file():
            raise ValueError(f"handoff_file 不存在：{hp}")
        spec_content = build_handoff_opening_prompt(
            hp.name,
            chain_segment=int(args.get("chain_segment") or 2),
            objective=str(args.get("title") or ""),
            model_name=args.get("model"),
            backend=resolve_cli_backend(args.get("backend"), args.get("model")),
        )
    else:
        raise ValueError("必须提供 spec、spec_file 或 handoff_file 之一")

    # Secret preflight guard (default: auto_replace risky tokens/prefixes with neutral sample word)
    secret_warnings = scan_secret_risks(spec_content)
    guard_mode = settings.get("secret_guard_mode", "auto_replace")
    guard_replacement = settings.get("secret_guard_replacement", DEFAULT_SAMPLE_REPLACEMENT)
    if secret_warnings and guard_mode == "auto_replace":
        spec_content, replaced_cnt = sanitize_secret_text(spec_content, placeholder=guard_replacement)
        for item in secret_warnings:
            item["auto_replaced"] = True
            item["replaced_with"] = guard_replacement
    elif secret_warnings and guard_mode == "block" and not args.get("allow_secret_pattern_override"):
        return (
            {
                "blocked": True,
                "reason": "secret_guard_blocked",
                "message": f"派发内容命中 凭据/Token 风险模式，已阻止发送以免整条会话被自动清理。请改用明显本地测试样例词（如 {guard_replacement}）或字符串拼接。",
                "findings": secret_warnings,
            },
            True,
        )

    is_rotation_child = bool(args.get("_is_plugin_rotation_child"))
    recent_metas = _list_recent_task_metas(25, include_legacy=False) if not is_rotation_child else []
    dup_warning = None if is_rotation_child else check_duplicate_dispatch(spec_content, workdir, recent_metas)
    hygiene_warnings = inspect_repo_hygiene(workdir)

    custom_id = args.get("task_id")
    task_id = sanitize_task_id(custom_id)
    task_dir = TASKS_ROOT / task_id
    if task_dir.exists():
        if custom_id:
            raise ValueError(f"task_id '{task_id}' 已存在，请更换 task_id 或改用 relay_resume。")
        task_id = f"{task_id}-{uuid.uuid4().hex[:4]}"
        task_dir = TASKS_ROOT / task_id
    task_dir.mkdir(parents=True, exist_ok=False)
    (task_dir / "spec.md").write_text(spec_content, encoding="utf-8")
    root_orig_raw = args.get("_root_original_spec")
    root_spec_to_save = root_orig_raw if isinstance(root_orig_raw, str) and root_orig_raw.strip() else spec_content
    (task_dir / "root_spec.md").write_text(root_spec_to_save, encoding="utf-8")

    # Worktree creation OR reuse from parent handoff task
    reuse_from = args.get("reuse_worktree_from")
    worktree_info: Dict[str, Any] = {
        "enabled": False,
        "repo_root": None,
        "path": None,
        "branch": None,
        "base_commit": None,
    }
    effective_workdir = workdir

    if isinstance(reuse_from, str) and reuse_from.strip():
        _, parent_meta = _find_task_meta_across_roots(sanitize_task_id(reuse_from))
        if not parent_meta:
            raise ValueError(f"无法复用工作树：未找到父任务 `{reuse_from}`")
        pwt = dict(parent_meta.get("worktree") or {})
        if pwt.get("enabled") and pwt.get("path") and Path(pwt["path"]).is_dir():
            worktree_info = pwt
            worktree_info["reused_from"] = reuse_from
            effective_workdir = Path(parent_meta.get("effective_workdir") or pwt["path"]).resolve()
    elif bool(args.get("use_worktree", True)):
        git_root = detect_git_root(workdir)
        if git_root is not None:
            effective_workdir, worktree_info = create_managed_worktree(
                workdir=workdir,
                worktrees_root=WORKTREES_ROOT,
                task_id=task_id,
                base_ref=str(args.get("base_ref") or "HEAD"),
            )

    parent_task_id = args.get("parent_task_id")
    chain_id = str(args.get("chain_id") or f"chain-{task_id}")
    chain_segment = int(args.get("chain_segment") or 1)
    inherited_backend: Optional[str] = None
    if parent_task_id and not args.get("chain_segment"):
        _, pmeta = _find_task_meta_across_roots(sanitize_task_id(str(parent_task_id)))
        if pmeta:
            chain_id = str(pmeta.get("chain_id") or chain_id)
            chain_segment = int(pmeta.get("chain_segment") or 1) + 1
            inherited_backend = pmeta.get("cli_backend")
    cli_backend = resolve_cli_backend(args.get("backend") or inherited_backend, args.get("model"))

    base_commit = worktree_info.get("base_commit")
    if not base_commit:
        groot = detect_git_root(effective_workdir)
        if groot:
            base_commit = resolve_git_diff_base(groot)

    degraded_review_round = max(0, int(args.get("degraded_review_round") or 0))
    review_source_task_id = str(args.get("review_source_task_id") or "").strip() or None
    review_history = [dict(h) for h in (args.get("review_history") or []) if isinstance(h, dict)]

    meta: Dict[str, Any] = {
        "task_id": task_id,
        "cli_backend": cli_backend,
        "title": str(args.get("title") or telemetry.prompt_title(spec_content, task_id)),
        "chain_id": chain_id,
        "chain_segment": chain_segment,
        "parent_task_id": parent_task_id,
        "degraded_review_round": degraded_review_round,
        "review_source_task_id": review_source_task_id,
        "review_history": review_history,
        "created_at": telemetry.utc_now(),
        "updated_at": telemetry.utc_now(),
        "status": "starting",
        "round": 1,
        "session_id": None,
        "requested_workdir": str(workdir),
        "effective_workdir": str(effective_workdir),
        "base_commit": base_commit,
        "worktree": worktree_info,
        "spec_fingerprint": prompt_fingerprint(spec_content),
        "spec_tokens_sample": sorted(normalize_prompt_tokens(spec_content))[:60],
        "secret_warnings": secret_warnings,
        "hygiene_warnings": hygiene_warnings,
        "duplicate_warning": dup_warning,
        "total_duration_seconds": 0.0,
        "segments": [],
        "feedback": {},
    }
    _save_meta(task_dir, meta)

    rot_state = args.get("_rotation_state") if isinstance(args.get("_rotation_state"), dict) else None
    rot_wall_start = time.monotonic()
    if not is_rotation_child and rot_state is None:
        rot_state = {"lock": threading.Lock(), "slots": []}
        args = dict(args)
        args["_rotation_state"] = rot_state

    with claim_task(task_id):
        payload = _execute_closed_loop(
            req_id=req_id,
            task_id=task_id,
            task_dir=task_dir,
            meta=meta,
            initial_prompt=spec_content,
            effective_workdir=effective_workdir,
            settings=settings,
            call_args=args,
            is_resume=False,
            progress_token=progress_token,
            command_override=command_override,
        )

    is_err = payload.get("status") == "failed"

    # Plugin-level in-process rotation drain (top-level caller ONLY):
    # Wait for any degraded auto-restarted replacement chain to finish inside this single
    # MCP call so the main model AGY stays in zero-token sleep and only wakes up once!
    if not is_rotation_child and rot_state is not None:
        rotation_history: List[Dict[str, Any]] = []
        cur_payload = payload
        cur_err = is_err
        idx = 0
        while True:
            with rot_state["lock"]:
                if idx >= len(rot_state["slots"]):
                    break
                slot = rot_state["slots"][idx]
            idx += 1
            cur_meta = telemetry.read_meta(TASKS_ROOT / str(cur_payload.get("task_id") or "") / "meta.json") or {}
            rotation_history.append(
                {
                    "task_id": cur_payload.get("task_id"),
                    "session_id": cur_payload.get("session_id") or cur_meta.get("session_id"),
                    "parent_task_id": cur_meta.get("parent_task_id"),
                    "review_round": int(cur_meta.get("degraded_review_round") or 0),
                    "status": cur_payload.get("status"),
                    "min_top_p": (cur_payload.get("degradation") or {}).get("min_top_p"),
                    "degraded": bool((cur_payload.get("degradation") or {}).get("degraded")),
                    "degradation_detected_at": cur_meta.get("degradation_detected_at"),
                    "auto_restarted_at": cur_meta.get("auto_restarted_at"),
                    "restart_latency_ms": cur_meta.get("restart_latency_ms"),
                    "worktree_cleaned": bool((cur_payload.get("auto_cleanup") or {}).get("cleaned")),
                    "duration_seconds": cur_payload.get("duration_seconds"),
                    "replaced_by": slot.get("task_id"),
                }
            )
            worker = slot.get("thread")
            if worker is not None:
                worker.join()
            if slot.get("result") is not None:
                cur_payload = slot["result"]
                cur_err = bool(slot.get("is_err"))
            else:
                cur_payload = {
                    "task_id": slot.get("task_id"),
                    "status": "failed",
                    "error": slot.get("error") or "降智重开子任务未返回结果",
                    "degradation": {"degraded": False},
                    "agy_continuation": {
                        "recommended_action": "plugin_rotation_child_failed",
                        "reason": f"插件内自动重开任务 `{slot.get('task_id')}` 执行异常：{slot.get('error') or '未知错误'}",
                        "next_tool": None,
                        "next_call_params": None,
                    },
                }
                cur_err = True
        if rotation_history:
            final_meta = telemetry.read_meta(TASKS_ROOT / str(cur_payload.get("task_id") or "") / "meta.json") or {}
            rotation_history.append(
                {
                    "task_id": cur_payload.get("task_id"),
                    "session_id": cur_payload.get("session_id") or final_meta.get("session_id"),
                    "parent_task_id": final_meta.get("parent_task_id"),
                    "review_round": int(final_meta.get("degraded_review_round") or 0),
                    "status": cur_payload.get("status"),
                    "min_top_p": (cur_payload.get("degradation") or {}).get("min_top_p"),
                    "degraded": bool((cur_payload.get("degradation") or {}).get("degraded")),
                    "degradation_detected_at": final_meta.get("degradation_detected_at"),
                    "auto_restarted_at": final_meta.get("auto_restarted_at"),
                    "restart_latency_ms": final_meta.get("restart_latency_ms"),
                    "worktree_cleaned": bool((cur_payload.get("auto_cleanup") or {}).get("cleaned")),
                    "duration_seconds": cur_payload.get("duration_seconds"),
                    "replaced_by": None,
                }
            )
            cur_payload = dict(cur_payload)
            cur_payload["plugin_rotation"] = {
                "enabled": True,
                "rotations": len(rotation_history) - 1,
                "max_retries": int((settings.get("degradation") or {}).get("max_review_rounds", 8)),
                "root_task_id": task_id,
                "final_task_id": cur_payload.get("task_id"),
                "distinct_sessions": len({h.get("session_id") for h in rotation_history if h.get("session_id")}),
                "total_elapsed_seconds": round(time.monotonic() - rot_wall_start, 2),
                "history": rotation_history,
            }
            payload = cur_payload
            is_err = cur_err

    return payload, is_err


def handle_relay_resume(
    req_id: Any,
    args: Dict[str, Any],
    progress_token: Any = None,
    *,
    command_override: Optional[List[str]] = None,
) -> Tuple[Dict[str, Any], bool]:
    _maybe_hot_reload_engine()
    settings = telemetry.load_settings(STATE_ROOT)
    task_id_raw = args.get("task_id")
    if not task_id_raw:
        raise ValueError("必须提供 task_id")
    task_id = sanitize_task_id(str(task_id_raw))
    found_root, meta = _find_task_meta_across_roots(task_id)
    if not meta or found_root is None:
        raise ValueError(f"未找到任务：{task_id}")
    task_dir = found_root / "tasks" / task_id
    if not meta.get("session_id"):
        raise ValueError(f"任务 `{task_id}` 缺少 session_id，无法续接。")

    # Hard block resume if previous round already tripped 104~120 turn / 320K~400K / 400 rollover
    compliance = ((meta.get("relay_state") or {}).get("compliance")) or {}
    if compliance.get("resume_blocked") and not args.get("force_resume"):
        return (
            {
                "task_id": task_id,
                "blocked": True,
                "reason": "resume_blocked_rollover_required",
                "message": (
                    f"任务 `{task_id}` 已达到 104~130 轮（140 次调用上限）或 320K~400K 交接熔断线，禁止对原 session 继续 resume（以免触发 HTTP 400）。"
                    "请直接使用 agy_continuation.next_call_params 调用 relay_dispatch 开启新段接力会话。"
                ),
                "agy_continuation": meta.get("agy_continuation"),
            },
            True,
        )

    feedback_text = args.get("feedback")
    feedback_file = args.get("feedback_file")
    if feedback_file:
        fp = Path(feedback_file).expanduser().resolve()
        if not fp.is_file():
            raise ValueError(f"feedback_file 不存在：{fp}")
        fb_content = fp.read_text(encoding="utf-8")
    elif isinstance(feedback_text, str) and feedback_text.strip():
        fb_content = feedback_text
    else:
        fb_content = "继续"

    secret_warnings = scan_secret_risks(fb_content)
    guard_mode = settings.get("secret_guard_mode", "auto_replace")
    guard_replacement = settings.get("secret_guard_replacement", DEFAULT_SAMPLE_REPLACEMENT)
    if secret_warnings and guard_mode == "auto_replace":
        fb_content, _ = sanitize_secret_text(fb_content, placeholder=guard_replacement)
    elif secret_warnings and guard_mode == "block" and not args.get("allow_secret_pattern_override"):
        return (
            {
                "blocked": True,
                "reason": "secret_guard_blocked",
                "message": f"续接反馈命中 凭据/Token 风险模式，已拦截。请改用本地测试样例词（如 {guard_replacement}）后重试。",
                "findings": secret_warnings,
            },
            True,
        )

    effective_workdir = Path(meta["effective_workdir"]).resolve()
    if not effective_workdir.is_dir():
        raise ValueError(f"工作目录已不存在：{effective_workdir}")

    meta["round"] = int(meta.get("round") or 1) + 1
    (task_dir / f"feedback-r{meta['round']}.md").write_text(fb_content, encoding="utf-8")

    with claim_task(task_id):
        payload = _execute_closed_loop(
            req_id=req_id,
            task_id=task_id,
            task_dir=task_dir,
            meta=meta,
            initial_prompt=fb_content,
            effective_workdir=effective_workdir,
            settings=settings,
            call_args=args,
            is_resume=True,
            progress_token=progress_token,
            command_override=command_override,
        )
    return payload, payload["status"] == "failed"


def handle_relay_steer(args: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
    task_id = sanitize_task_id(str(args.get("task_id") or ""))
    message = str(args.get("message") or "").strip()
    if not message:
        raise ValueError("必须提供要实时注入的 message 指令内容")

    settings = telemetry.load_settings(STATE_ROOT)
    findings = scan_secret_risks(message)
    guard_mode = settings.get("secret_guard_mode", "auto_replace")
    guard_replacement = settings.get("secret_guard_replacement", DEFAULT_SAMPLE_REPLACEMENT)
    if findings and guard_mode == "auto_replace":
        message, _ = sanitize_secret_text(message, placeholder=guard_replacement)
    elif findings and guard_mode == "block" and not args.get("allow_secret_pattern_override"):
        return {"steered": False, "blocked": True, "findings": findings, "message": "注入指令命中凭据风险模式，已拦截。"}, True

    with ACTIVE_LOCK:
        entry = ACTIVE_BY_TASK_ID.get(os.path.normcase(task_id))
    if not entry:
        return {"task_id": task_id, "steered": False, "error": "该任务当前未在运行中，无法执行原生 turn/steer 实时注入。"}, True

    active_turn = entry["active_turn"]
    thread_id = active_turn.get("thread_id")
    turn_id = active_turn.get("turn_id")
    if not thread_id or not turn_id:
        return {"task_id": task_id, "steered": False, "error": "当前任务尚未进入活跃 turnId，请稍后重试。"}, True

    res = entry["client"].turn_steer(thread_id=thread_id, expected_turn_id=turn_id, text=message)
    return {
        "task_id": task_id,
        "thread_id": thread_id,
        "turn_id": res.get("turnId") or turn_id,
        "steered": True,
        "message": "已通过 Codex 原生 turn/steer 接口将指令实时注入正在运行的回合。",
    }, False


def handle_relay_status(args: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
    settings = telemetry.load_settings(STATE_ROOT)
    stale_threshold_sec = float(settings.get("status_stale_threshold_sec", 600))
    task_id_raw = args.get("task_id")
    if task_id_raw:
        task_id = sanitize_task_id(str(task_id_raw))
        found_root, meta = _find_task_meta_across_roots(task_id)
        if not meta:
            return {"error": f"未找到任务：{task_id}"}, True
        tdir = (found_root / "tasks" / task_id) if found_root else None
        liveness = _inspect_task_liveness(meta, task_id, task_dir=tdir, stale_threshold_sec=stale_threshold_sec)
        return {**meta, **liveness}, False

    limit = max(0, int(args.get("limit", 20)))
    metas = _list_recent_task_metas(limit)
    items = []
    for m in metas:
        tid = m.get("task_id", "")
        sroot = m.get("_state_root")
        tdir = (Path(sroot) / "tasks" / tid) if sroot and tid else None
        liveness = _inspect_task_liveness(m, tid, task_dir=tdir, stale_threshold_sec=stale_threshold_sec)
        pstate = m.get("relay_state") or {}
        metrics = pstate.get("metrics") or {}
        deg = m.get("degradation") or pstate.get("degradation") or {}
        items.append(
            {
                "task_id": tid,
                "title": m.get("title") or tid,
                "status": m.get("status"),
                "alive": liveness["alive"],
                "process_alive": liveness["process_alive"],
                "stalled": liveness["stalled"],
                "idle_seconds": liveness["idle_seconds"],
                "last_event_at": liveness["last_event_at"],
                "last_event_method": liveness["last_event_method"],
                "chain_id": m.get("chain_id"),
                "chain_segment": m.get("chain_segment", 1),
                "relay_active": bool(pstate.get("active")),
                "matched_keyword": pstate.get("matched_keyword"),
                "effective_model": m.get("effective_model"),
                "effective_reasoning_effort": m.get("effective_reasoning_effort"),
                "user_turns": metrics.get("user_turns", 0),
                "assistant_turns": metrics.get("assistant_turns", 0),
                "context_input_tokens": metrics.get("context_input_tokens", 0),
                "cache_hit_ratio": metrics.get("cache_hit_ratio"),
                "min_top_p": deg.get("min_top_p"),
                "degraded": bool(deg.get("degraded")),
                "quarantined": bool(deg.get("quarantined")),
                "proxy_active": bool(deg.get("proxy_active") or m.get("top_p_proxy_active")),
                "review_round": int(deg.get("review_round") if deg.get("review_round") is not None else (m.get("degraded_review_round") or 0)),
                "max_review_rounds": int(deg.get("max_review_rounds") or 8),
                "review_limit_reached": bool(deg.get("review_limit_reached")),
                "quarantine_dir": deg.get("quarantine_dir"),
                "shallow_thinking_warning": bool((deg.get("reasoning_depth") or {}).get("shallow_thinking_warning")),
                "avg_reasoning_tokens": (deg.get("reasoning_depth") or {}).get("avg_reasoning_tokens"),
                "recommended_action": (m.get("agy_continuation") or {}).get("recommended_action"),
                "current_activity": m.get("current_activity"),
                "duration_seconds": m.get("total_duration_seconds") or m.get("duration_seconds"),
                "worktree_branch": (m.get("worktree") or {}).get("branch"),
                "worktree_cleaned": bool((m.get("worktree") or {}).get("cleaned_at")),
                "updated_at": m.get("updated_at"),
            }
        )
    return {"tasks": items, "total": len(items)}, False


def handle_relay_worktree_status(args: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
    tid = sanitize_task_id(str(args["task_id"])) if args.get("task_id") else None
    return inspect_worktrees(STATE_ROOT, task_id=tid, extra_roots=_legacy_roots()), False


def handle_relay_cleanup_worktree(args: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
    settings = telemetry.load_settings(STATE_ROOT)
    task_id = sanitize_task_id(str(args.get("task_id") or ""))
    with ACTIVE_LOCK:
        if os.path.normcase(task_id) in CLAIMED_TASKS:
            return {"task_id": task_id, "cleaned": False, "error": "任务仍在运行中，请先等待完成或取消后再清理。"}, True

    delete_branch = bool(args.get("delete_branch", True))
    clean_logs = str(args.get("clean_logs") or settings.get("default_clean_logs", "compact"))
    if clean_logs not in ("compact", "all", "none"):
        raise ValueError("clean_logs 仅支持 compact / all / none")
    require_pushed = (
        bool(args["require_pushed"])
        if args.get("require_pushed") is not None
        else bool(settings.get("require_git_push_before_cleanup", True))
    )
    force = bool(args.get("force", False))
    res, is_err = cleanup_task_worktree(
        state_root=STATE_ROOT,
        task_id=task_id,
        delete_branch=delete_branch,
        clean_logs=clean_logs,
        require_pushed=require_pushed,
        allow_zero_change=bool(settings.get("auto_cleanup_zero_change", True)),
        allow_merged_to_main=bool(settings.get("auto_cleanup_merged_to_main", True)),
        force=force,
        extra_roots=_legacy_roots(),
    )
    if not is_err:
        with MONITOR_WT_CACHE_LOCK:
            MONITOR_WT_CACHE["data"] = None
    return res, is_err


def handle_relay_cleanup_stale(args: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
    settings = telemetry.load_settings(STATE_ROOT)
    dry_run = bool(args.get("dry_run", True))
    require_pushed = (
        bool(args["require_pushed"])
        if args.get("require_pushed") is not None
        else bool(settings.get("require_git_push_before_cleanup", True))
    )
    clean_logs = str(args.get("clean_logs") or settings.get("default_clean_logs", "compact"))
    delete_branch = bool(args.get("delete_branch", True))
    res = cleanup_stale_worktrees(
        state_root=STATE_ROOT,
        dry_run=dry_run,
        require_pushed=require_pushed,
        allow_zero_change=bool(settings.get("auto_cleanup_zero_change", True)),
        allow_merged_to_main=bool(settings.get("auto_cleanup_merged_to_main", True)),
        clean_logs=clean_logs,
        delete_branch=delete_branch,
        extra_roots=_legacy_roots(),
        cleanup_codex_rollouts=bool(settings.get("auto_cleanup_codex_rollouts", True)),
        codex_rollout_retention_days=int(settings.get("codex_rollout_retention_days", 3)),
    )
    if not dry_run:
        with MONITOR_WT_CACHE_LOCK:
            MONITOR_WT_CACHE["data"] = None
    return res, False


def _ensure_cloud_rules_poller() -> None:
    try:
        cloud_rules.ensure_background_poller(
            STATE_ROOT,
            lambda: telemetry.load_settings(STATE_ROOT, apply_cloud=False).get("cloud_rules") or {},
        )
    except Exception:
        pass


def handle_relay_settings(args: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
    updates = args.get("updates")
    updated = False
    if isinstance(updates, dict) and updates:
        saved = telemetry.save_settings(STATE_ROOT, updates)
        updated = True
    else:
        saved = telemetry.load_settings(STATE_ROOT)

    cloud_sync_res = None
    if args.get("sync_cloud_rules"):
        try:
            importlib.reload(cloud_rules)
        except Exception:
            pass
        cloud_sync_res = cloud_rules.sync_cloud_rules_once(
            STATE_ROOT,
            saved.get("cloud_rules"),
            force=True,
        )
        saved = telemetry.load_settings(STATE_ROOT)

    result: Dict[str, Any] = {
        "settings": telemetry.redact_settings_for_display(saved),
        "updated": updated,
        "hot_reload": get_hot_reload_status(),
        "cloud_rules_status": cloud_rules.get_cloud_rules_status(STATE_ROOT, saved.get("cloud_rules")),
    }
    if cloud_sync_res is not None:
        result["cloud_rules_sync"] = cloud_sync_res
    if args.get("test_smtp"):
        smtp_test = send_test_smtp_email(settings=saved, smtp_factory=args.get("_smtp_factory"))
        result["smtp_test"] = smtp_test
        return result, not bool(smtp_test.get("ok"))
    return result, False


def handle_relay_cancel(args: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
    task_id = sanitize_task_id(str(args.get("task_id") or ""))
    with ACTIVE_LOCK:
        entry = ACTIVE_BY_TASK_ID.get(os.path.normcase(task_id))
    if not entry:
        return {"task_id": task_id, "cancelled": False, "message": "未发现该任务的活跃进程。"}, False
    entry["cancel_flag"].set()
    active_turn = entry["active_turn"]
    if active_turn.get("thread_id") and active_turn.get("turn_id"):
        try:
            entry["client"].turn_interrupt(thread_id=active_turn["thread_id"], turn_id=active_turn["turn_id"])
        except Exception:
            pass
    return {"task_id": task_id, "cancelled": True, "message": "已发送原生 turn/interrupt 终止正在运行的任务。"}, False


def handle_relay_feedback(args: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
    task_id = sanitize_task_id(str(args.get("task_id") or ""))
    return telemetry.record_feedback(STATE_ROOT, task_id, args), False


MONITOR_WT_CACHE_LOCK = threading.Lock()
MONITOR_WT_CACHE: Dict[str, Any] = {"ts": 0.0, "data": None}


def _get_cached_monitor_worktrees(legacy: List[Path], ttl_sec: float = 12.0) -> Dict[str, Any]:
    now = time.monotonic()
    with MONITOR_WT_CACHE_LOCK:
        if MONITOR_WT_CACHE["data"] is not None and (now - float(MONITOR_WT_CACHE["ts"])) < ttl_sec:
            return MONITOR_WT_CACHE["data"]
    data = inspect_worktrees(STATE_ROOT, extra_roots=legacy, max_items=30, fast_mode=True)
    with MONITOR_WT_CACHE_LOCK:
        MONITOR_WT_CACHE["ts"] = time.monotonic()
        MONITOR_WT_CACHE["data"] = data
    return data


def handle_relay_monitor(args: Dict[str, Any]) -> Tuple[Dict[str, Any], str]:
    limit = max(0, int(args.get("limit", 25)))
    selected_id = sanitize_task_id(str(args["task_id"])) if args.get("task_id") else None
    settings_raw = telemetry.load_settings(STATE_ROOT)
    settings_safe = telemetry.redact_settings_for_display(settings_raw)
    legacy = _legacy_roots()
    status_data, _ = handle_relay_status({"limit": limit})
    wt_data = _get_cached_monitor_worktrees(legacy)
    deg_state = load_degradation_state(STATE_ROOT)
    selected_detail = None
    if selected_id:
        _, selected_detail = _find_task_meta_across_roots(selected_id)

    tasks = status_data["tasks"]
    active_count = sum(1 for t in tasks if t.get("alive"))
    stalled_count = sum(1 for t in tasks if t.get("stalled"))
    quarantined_count = sum(1 for t in tasks if t.get("quarantined"))
    cloud_status = cloud_rules.get_cloud_rules_status(STATE_ROOT, settings_raw.get("cloud_rules"))
    eff_th = settings_safe.get("thresholds") or {}
    eff_max_turns = int(eff_th.get("hard_max_turns") or 130)
    eff_max_ctx_k = int(eff_th.get("hard_max_context_tokens") or 400000) // 1000
    payload = {
        "server_time": telemetry.utc_now(),
        "ui_mode": "desktop" if CLIENT_SUPPORTS_UI else "cli_text",
        "active_count": active_count,
        "stalled_count": stalled_count,
        "total": wt_data.get("total_tasks", len(tasks)),
        "shown_tasks": len(tasks),
        "quarantined_count": quarantined_count,
        "degradation_summary": deg_state,
        "tasks": tasks,
        "selected_task": selected_detail,
        "worktrees": wt_data,
        "settings": settings_safe,
        "cloud_rules_status": cloud_status,
        "state_dir": str(STATE_ROOT),
        "legacy_state_dirs": [str(p) for p in legacy],
    }

    # Clean Chinese text summary (unified data source with AGY Desktop Monitor!)
    deg_cfg = settings_safe.get("degradation") or {}
    stalled_tag = f" · 卡死 {stalled_count}" if stalled_count else ""
    cr_rev = cloud_status.get("active_revision") or "-"
    lines = [
        f"Relay 监控总览（{'桌面视图' if CLIENT_SUPPORTS_UI else 'CLI 纯文本模式'} · 统一状态目录：{STATE_ROOT}）：运行中 {active_count}{stalled_tag} / 累计 {payload['total']} | 活跃工作树 {wt_data['active_worktrees']} ({wt_data['total_worktree_size_mb']} MB)",
        f"规则模式：{settings_safe['optimization_mode']} | 云端规则：{cr_rev}（{'自动同步' if cloud_status.get('enabled') else '已关闭'} · 限额 {eff_max_turns}轮/{eff_th.get('hard_max_calls', 140)}次/{eff_max_ctx_k}K）| 降智监测：{'开启' if deg_cfg.get('enabled', True) else '关闭'}（连续降智 {deg_state.get('consecutive_degraded_count', 0)}/{deg_cfg.get('consecutive_alert_threshold', 3)} · 累计隔离 {quarantined_count}）| 自动清理工作树：{'开启' if settings_safe.get('auto_cleanup_worktree', True) else '关闭'} | Push 校验：{'开启' if settings_safe['require_git_push_before_cleanup'] else '关闭'}",
    ]
    for t in tasks[:12]:
        tag = f"Relay:{t['matched_keyword']}" if t.get("relay_active") else "原生"
        if t.get("stalled"):
            disp_status = "stalled"
        elif t.get("status") == "running" and not t.get("process_alive"):
            disp_status = "interrupted/stale"
        else:
            disp_status = t.get("status")
        tp_val = t.get("min_top_p")
        tp_tag = ""
        if t.get("degraded"):
            tp_tag = f" | ⚠降智隔离 top_p={tp_val}"
        elif isinstance(tp_val, (int, float)):
            tp_tag = f" | top_p={tp_val}"
        lines.append(
            f"- [{disp_status}] {t['task_id']} ({tag} · {t.get('effective_model') or '-'}) | "
            f"用户 {t['user_turns']} 轮 · 助手 {t['assistant_turns']}/{eff_max_turns} 轮 · 上下文 {int(t['context_input_tokens'] or 0) // 1000}K/{eff_max_ctx_k}K{tp_tag} | "
            f"{t.get('current_activity') or '—'}"
        )
    return payload, "\n".join(lines)


TOOL_DEFINITIONS: List[Dict[str, Any]] = [
    {
        "name": "relay_dispatch",
        "description": (
            "异步派发开发任务到本机 Codex CLI（原生 app-server 双向事件流，background: always 零 Token 休眠唤醒）。"
            "仅在命中自定义供应商关键词（默认 relay / proxy）时启用两轮用户交互与 >20 轮保底、支持云端规则热重载的 80% 安全冗余交接预警（默认 104 轮 / 112 次调用 / 320K 输入；92% 软停 120/129/368K；硬上限 130 轮 / 140 次 / 400K）原生 turn/steer 与全自动交接闭环；"
            "绝不修改本机原有 ~/.codex/config.toml。调用后严禁轮询或 sleep，请直接等待自动唤醒。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "workdir": {"type": "string", "description": "目标项目绝对路径。"},
                "spec": {"type": "string", "description": "自包含 Markdown 任务规格说明。"},
                "spec_file": {"type": "string", "description": "Markdown 任务规格文件路径。"},
                "handoff_file": {"type": "string", "description": "交接续接时指向 HANDOFF.md 路径。"},
                "title": {"type": "string", "description": "任务简短中文/英文标题。"},
                "task_id": {"type": "string", "description": "可选任务短标识。"},
                "parent_task_id": {"type": "string", "description": "交接续接时的上一段 task_id。"},
                "chain_id": {"type": "string", "description": "交接链 ID。"},
                "degraded_review_round": {"type": "integer", "minimum": 0, "description": "降智打回重开 / 多轮降智审查轮次（0=原始任务，1~8=第 1~8 次，跑满上限后汇报主模型 AGY）。"},
                "review_source_task_id": {"type": "string", "description": "多轮降智审查对应的原始降智任务 task_id。"},
                "review_history": {"type": "array", "items": {"type": "object"}, "description": "多轮降智审查的历次降智与审查轨迹记录。"},
                "reuse_worktree_from": {"type": "string", "description": "交接续接时直接复用上一段任务的工作树。"},
                "use_worktree": {"type": "boolean", "default": True, "description": "是否在独立受管 Git Worktree 中执行（默认 true；非 Git 目录会自动平滑跳过，无需预先 git init）。"},
                "base_ref": {"type": "string", "default": "HEAD", "description": "新建工作树的基线 Git ref。"},
                "model": {"type": "string", "description": "可选临时模型覆盖（不写回 config.toml）。"},
                "backend": {
                    "type": "string",
                    "enum": ["codex", "opencode", "auto"],
                    "default": "codex",
                    "description": "执行后端 CLI：codex（默认，Codex CLI app-server）、opencode（本机 OpenCode CLI headless serve，支持 Gemini Neon 等模型全套轮次/上下文守卫与交接闭环）、auto（命中 gemini/neon 模型自动走 opencode，其余走 codex）。",
                },
                "reasoning_effort": {"type": "string", "description": "可选临时推理档位（medium / high / xhigh 等）。"},
                "fast_mode": {"type": "boolean", "description": "可选开启/关闭 fast/priority service_tier。"},
                "enable_websockets": {"type": "boolean", "description": "可选开启/关闭临时进程级 WebSocket（supports_websockets + responses_websockets_v2，不改 config.toml）。"},
                "low_cpu_mode": {"type": "boolean", "default": True, "description": "默认低 CPU 负载模式：以 BELOW_NORMAL 优先级启动 Codex CLI 进程树并限制并发线程池。"},
                "permission_mode": {
                    "type": "string",
                    "enum": ["full_access", "workspace_write", "read_only"],
                    "default": "full_access",
                    "description": "权限模式。默认 full_access（推荐：规避 workspace_write 触发内置 Guardian 调用裸名 gpt-5.6-luna 卡死/400 及 Windows index.lock EPERM）。",
                },
                "execution_mode": {"type": "string", "enum": ["host_isolated", "docker_sandbox"]},
                "optimization_mode": {"type": "string", "enum": ["auto", "force_on", "off"]},
                "extra_writable_dirs": {"type": "array", "items": {"type": "string"}},
                "allow_secret_pattern_override": {"type": "boolean", "default": False},
            },
            "required": ["workdir"],
        },
    },
    {
        "name": "relay_resume",
        "description": (
            "在同一 Codex 会话内异步发送真实审查意见或测试续接指令（background: always 零 Token 休眠唤醒）。"
            "若原会话已达 104~130 轮（140 次调用上限）或 320K~400K 交接熔断线，将自动拦截并提示改用 relay_dispatch 无缝开启新段。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "需要续接的 task_id。"},
                "feedback": {"type": "string", "description": "具体审查意见、测试验证指令或修复要求。"},
                "feedback_file": {"type": "string", "description": "Markdown 反馈文件路径。"},
                "model": {"type": "string"},
                "reasoning_effort": {"type": "string"},
                "fast_mode": {"type": "boolean"},
                "enable_websockets": {"type": "boolean"},
                "low_cpu_mode": {"type": "boolean", "default": True},
                "permission_mode": {
                    "type": "string",
                    "enum": ["full_access", "workspace_write", "read_only"],
                    "description": "可选覆盖权限模式；对因 workspace_write 触发 Guardian (gpt-5.6-luna) 卡死的原会话可传 full_access 无损续接。",
                },
                "force_resume": {"type": "boolean", "default": False},
                "allow_secret_pattern_override": {"type": "boolean", "default": False},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "relay_steer",
        "description": "向正在运行中的 Codex 会话通过原生 turn/steer 接口毫秒级注入实时指令（中途纠偏、补充约束或提前触发写 HANDOFF.md）。",
        "_meta": {"ui": {"visibility": ["model", "app"]}},
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "正在运行的 task_id。"},
                "message": {"type": "string", "description": "要实时注入的指令内容。"},
                "allow_secret_pattern_override": {"type": "boolean", "default": False},
            },
            "required": ["task_id", "message"],
        },
    },
    {
        "name": "relay_status",
        "description": "非阻塞查看单个或近期任务状态、原生轮数、400K 上下文水位、缓存命中率与交接链。仅在用户主动询问时调用，严禁轮询。",
        "_meta": {"ui": {"visibility": ["model", "app"]}},
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "limit": {"type": "integer", "default": 20},
            },
        },
    },
    {
        "name": "relay_worktree_status",
        "description": "原生读取所有受管 Git 工作树路径、分支、未提交状态、远端 git push 推送状态以及 Worktree 与大日志的磁盘体积。",
        "_meta": {"ui": {"visibility": ["model", "app"]}},
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "可选，仅查看指定任务。"},
            },
        },
    },
    {
        "name": "relay_cleanup_worktree",
        "description": "清理指定任务的大体积 Git 工作树、临时本地分支与过程大日志（默认 compact 模式保留轻量 meta.json 与遥测汇总）。是否校验已 git push 遵循全局开关并可单次覆盖。",
        "_meta": {"ui": {"visibility": ["model", "app"]}},
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "delete_branch": {"type": "boolean", "default": True},
                "clean_logs": {"type": "string", "enum": ["compact", "all", "none"]},
                "require_pushed": {"type": "boolean", "description": "可选覆盖全局 git push 校验开关。"},
                "force": {"type": "boolean", "default": False},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "relay_cleanup_stale",
        "description": "批量扫描并清理历史上已结束任务残留的工作树与大体积日志（默认 dry_run=true 先预览）。",
        "_meta": {"ui": {"visibility": ["model", "app"]}},
        "inputSchema": {
            "type": "object",
            "properties": {
                "dry_run": {"type": "boolean", "default": True},
                "require_pushed": {"type": "boolean"},
                "clean_logs": {"type": "string", "enum": ["compact", "all", "none"]},
                "delete_branch": {"type": "boolean", "default": True},
            },
        },
    },
    {
        "name": "relay_settings",
        "description": "读取或更新 Codex Relay Castor 配置（自定义供应商关键词、云端动态规则自动拉取与热重载、降智监测与本地 SMTP 告警、工作树自动清理、Windows 沙箱防锁死、自动交接阈值、双底线保底等）。传 sync_cloud_rules=true 可立即拉取并热重载云端规则；传 test_smtp=true 可测试本地 SMTP 告警邮件连通性。",
        "_meta": {"ui": {"visibility": ["model", "app"]}},
        "inputSchema": {
            "type": "object",
            "properties": {
                "updates": {"type": "object", "description": "要合并更新的配置键值；省略则返回当前完整配置（SMTP 密码自动脱敏）。"},
                "sync_cloud_rules": {"type": "boolean", "default": False, "description": "是否立即向云端拉取最新 rules/cloud_rules.json 并执行校验与热重载。"},
                "test_smtp": {"type": "boolean", "default": False, "description": "是否使用当前配置发送一封本地 SMTP 连通性测试邮件。"},
            },
        },
    },
    {
        "name": "relay_cancel",
        "description": "通过原生 turn/interrupt 立即中止正在运行的任务。",
        "_meta": {"ui": {"visibility": ["model", "app"]}},
        "inputSchema": {
            "type": "object",
            "properties": {"task_id": {"type": "string"}},
            "required": ["task_id"],
        },
    },
    {
        "name": "relay_feedback",
        "description": "记录任务验收评分、结论与备注，并同步轻量遥测汇总。",
        "_meta": {"ui": {"visibility": ["model", "app"]}},
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "rating": {"type": "integer", "minimum": 1, "maximum": 5},
                "verdict": {"type": "string", "enum": list(telemetry.VERDICTS)},
                "notes": {"type": "string"},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "relay_monitor",
        "title": "Relay 监控面板",
        "description": "在 Antigravity 桌面客户端打开全面汉化的 Relay 监控面板（侧边栏或全页）；在 AGY CLI 下自动返回结构化中文文本总览。",
        "_meta": {
            "ui": {"resourceUri": MONITOR_URI, "visibility": ["model", "app"]},
            "com.google.antigravity/ui": {
                "entrypoints": [
                    {"type": "aux_pane", "title": "Relay 监控面板"},
                    {"type": "global", "title": "Relay 监控面板"},
                ]
            },
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "limit": {"type": "integer", "default": 25},
            },
        },
    },
]


def read_monitor_html() -> str:
    try:
        html = MONITOR_HTML_PATH.read_text(encoding="utf-8")
        if html.strip():
            return html
    except (OSError, UnicodeError):
        pass
    return (
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>Relay 监控面板</title>'
        "</head><body><p>未找到 monitor.html，请检查 Codex Relay Castor 插件安装完整性。</p></body></html>"
    )


def dispatch_tool_call(req_id: Any, params: Dict[str, Any], progress_token: Any = None) -> None:
    tool_name = params.get("name")
    arguments = params.get("arguments") or {}
    if not isinstance(arguments, dict):
        send_error(req_id, -32602, "工具参数必须是 JSON 对象")
        return

    try:
        structured: Optional[Dict[str, Any]] = None
        content_text: Optional[str] = None
        if tool_name == "relay_dispatch":
            payload, is_err = handle_relay_dispatch(req_id, arguments, progress_token)
        elif tool_name == "relay_resume":
            payload, is_err = handle_relay_resume(req_id, arguments, progress_token)
        elif tool_name == "relay_steer":
            payload, is_err = handle_relay_steer(arguments)
            structured = payload
        elif tool_name == "relay_status":
            payload, is_err = handle_relay_status(arguments)
            structured = payload
        elif tool_name == "relay_worktree_status":
            payload, is_err = handle_relay_worktree_status(arguments)
            structured = payload
        elif tool_name == "relay_cleanup_worktree":
            payload, is_err = handle_relay_cleanup_worktree(arguments)
            structured = payload
        elif tool_name == "relay_cleanup_stale":
            payload, is_err = handle_relay_cleanup_stale(arguments)
            structured = payload
        elif tool_name == "relay_settings":
            payload, is_err = handle_relay_settings(arguments)
            structured = payload
        elif tool_name == "relay_cancel":
            payload, is_err = handle_relay_cancel(arguments)
            structured = payload
        elif tool_name == "relay_feedback":
            payload, is_err = handle_relay_feedback(arguments)
            structured = payload
        elif tool_name == "relay_monitor":
            payload, content_text = handle_relay_monitor(arguments)
            structured, is_err = payload, False
        else:
            send_error(req_id, -32602, f"未知工具：{tool_name}")
            return

        if content_text is None:
            content_text = json.dumps(payload, ensure_ascii=False, indent=2)
        result: Dict[str, Any] = {"content": [{"type": "text", "text": content_text}], "isError": is_err}
        if structured is not None:
            result["structuredContent"] = structured
        send_result(req_id, result)
    except Exception as exc:
        log_err(f"工具 `{tool_name}` 执行失败：{exc}")
        send_result(
            req_id,
            {
                "content": [{"type": "text", "text": json.dumps({"error": str(exc)}, ensure_ascii=False, indent=2)}],
                "isError": True,
            },
        )


def handle_message(msg: Dict[str, Any]) -> None:
    global CLIENT_SUPPORTS_UI, CLIENT_LOG_LEVEL
    _ensure_cloud_rules_poller()
    method = msg.get("method")
    req_id = msg.get("id")
    is_notification = "id" not in msg or req_id is None
    params = msg.get("params") or {}
    if not isinstance(params, dict):
        if not is_notification:
            send_error(req_id, -32602, "params 必须是 JSON 对象")
        return

    if method == "initialize":
        if is_notification:
            return
        req_proto = params.get("protocolVersion")
        proto = req_proto if req_proto in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
        caps: Dict[str, Any] = {"tools": {"listChanged": False}, "resources": {"listChanged": False}, "logging": {}}
        client_caps = params.get("capabilities")
        exts = client_caps.get("extensions") if isinstance(client_caps, dict) else None
        ui_cap = exts.get(MCP_APPS_EXTENSION) if isinstance(exts, dict) else None
        mimes = ui_cap.get("mimeTypes") if isinstance(ui_cap, dict) else None
        CLIENT_SUPPORTS_UI = isinstance(mimes, list) and MONITOR_MIME in mimes
        if CLIENT_SUPPORTS_UI:
            caps["extensions"] = {MCP_APPS_EXTENSION: {}}
        send_result(
            req_id,
            {
                "protocolVersion": proto,
                "capabilities": caps,
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": (
                    "Codex Relay Castor 异步 MCP 服务：relay_dispatch 与 relay_resume 为后台零 Token 休眠任务，"
                    "派发后严禁轮询或 sleep，请等待系统自动唤醒并消费返回中的 relay_state 与 agy_continuation。"
                ),
            },
        )
        return

    if method == "notifications/initialized":
        return

    if method == "notifications/cancelled":
        cancel_id = params.get("requestId")
        with ACTIVE_LOCK:
            entry = ACTIVE_BY_REQ_ID.get(cancel_id)
        if entry is not None:
            entry["cancel_flag"].set()
            active_turn = entry["active_turn"]
            if active_turn.get("thread_id") and active_turn.get("turn_id"):
                try:
                    entry["client"].turn_interrupt(thread_id=active_turn["thread_id"], turn_id=active_turn["turn_id"])
                except Exception:
                    pass
        return

    if method == "ping":
        if not is_notification:
            send_result(req_id, {})
        return

    if method == "tools/list":
        if not is_notification:
            tools = TOOL_DEFINITIONS if CLIENT_SUPPORTS_UI else [
                {k: v for k, v in t.items() if k != "_meta"} for t in TOOL_DEFINITIONS
            ]
            send_result(req_id, {"tools": tools})
        return

    if method == "logging/setLevel":
        if not is_notification:
            lvl = params.get("level")
            if lvl not in LOG_LEVELS:
                send_error(req_id, -32602, "无效日志级别")
            else:
                with LOG_LEVEL_LOCK:
                    CLIENT_LOG_LEVEL = lvl
                send_result(req_id, {})
        return

    if method == "resources/list":
        if not is_notification:
            res = (
                [
                    {
                        "uri": MONITOR_URI,
                        "name": "codex_relay_castor_monitor",
                        "title": "Relay 监控面板",
                        "description": "全面汉化的 Relay 实时监控面板：动态云端规则、轮数/调用数/上下文水位、交接链、工作树清理与设置开关。",
                        "mimeType": MONITOR_MIME,
                    }
                ]
                if CLIENT_SUPPORTS_UI
                else []
            )
            send_result(req_id, {"resources": res})
        return

    if method == "resources/read":
        if not is_notification:
            if params.get("uri") != MONITOR_URI:
                send_error(req_id, -32002, "未找到指定资源")
            else:
                send_result(
                    req_id,
                    {
                        "contents": [
                            {
                                "uri": MONITOR_URI,
                                "mimeType": MONITOR_MIME,
                                "text": read_monitor_html(),
                                "_meta": {"ui": {"prefersBorder": False}},
                            }
                        ]
                    },
                )
        return

    if method == "tools/call":
        if is_notification:
            return
        meta_p = params.get("_meta")
        progress_token = meta_p.get("progressToken") if isinstance(meta_p, dict) else None
        t = threading.Thread(target=dispatch_tool_call, args=(req_id, params, progress_token), daemon=True)
        with ACTIVE_LOCK:
            INFLIGHT_THREADS[:] = [th for th in INFLIGHT_THREADS if th.is_alive()]
            INFLIGHT_THREADS.append(t)
        t.start()
        return

    if not is_notification:
        send_error(req_id, -32601, f"不支持的方法：{method}")


def _reap_finished_task_processes() -> int:
    """Safely terminate idle lingering opencode/codex processes belonging to already-finished tasks.

    Never touches any task whose status is `running` or still tracked in ACTIVE_BY_TASK_ID.
    """
    reaped = 0
    if not TASKS_ROOT.is_dir():
        return 0
    with ACTIVE_LOCK:
        active_pids = set()
        for entry in ACTIVE_BY_REQ_ID.values():
            p = getattr(entry.get("client"), "pid", None)
            if isinstance(p, int) and p > 0:
                active_pids.add(p)
    try:
        for task_dir in TASKS_ROOT.iterdir():
            if not task_dir.is_dir():
                continue
            meta = read_json_file(task_dir / "meta.json")
            if not isinstance(meta, dict):
                continue
            if str(meta.get("status") or "").lower() == "running":
                continue
            pid = meta.get("pid")
            job_name = meta.get("windows_job")
            if not isinstance(pid, int) or pid <= 0 or pid in active_pids:
                continue
            if not is_pid_alive(pid):
                continue
            try:
                if WINDOWS and terminate_recorded_job(pid, str(job_name) if job_name else None):
                    reaped += 1
                    continue
                if WINDOWS:
                    # Only kill if verified to be an idle opencode/codex process
                    out = subprocess.run(
                        ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                        capture_output=True,
                        text=True,
                        timeout=3.0,
                        check=False,
                    ).stdout.lower()
                    if "opencode" in out or "codex" in out:
                        subprocess.run(
                            ["taskkill", "/T", "/F", "/PID", str(pid)],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=5.0,
                            check=False,
                        )
                        reaped += 1
            except Exception:
                pass
    except OSError:
        pass
    return reaped


def cleanup_all_active() -> None:
    with ACTIVE_LOCK:
        entries = list(ACTIVE_BY_REQ_ID.values())
    for entry in entries:
        entry["cancel_flag"].set()
        try:
            entry["client"].close()
        except Exception:
            pass
    try:
        _reap_finished_task_processes()
    except Exception:
        pass
    shutdown_all_proxies()


def main() -> int:
    import atexit

    configure_stdio()
    TASKS_ROOT.mkdir(parents=True, exist_ok=True)
    WORKTREES_ROOT.mkdir(parents=True, exist_ok=True)
    atexit.register(cleanup_all_active)
    try:
        _reap_finished_task_processes()
    except Exception:
        pass

    def _on_sig(signum: int, _frame: Any) -> None:
        log_err(f"收到信号 {signum}，正在关闭活跃任务。")
        cleanup_all_active()
        sys.exit(0)

    signal.signal(signal.SIGTERM, _on_sig)
    signal.signal(signal.SIGINT, _on_sig)

    try:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                send_error(None, -32700, f"JSON 解析错误：{exc}")
                continue
            if isinstance(msg, dict):
                handle_message(msg)
        # Allow any in-flight tool replies to flush cleanly when stdin hits EOF.
        with ACTIVE_LOCK:
            threads = list(INFLIGHT_THREADS)
        for th in threads:
            th.join(timeout=5.0)
    finally:
        cleanup_all_active()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
