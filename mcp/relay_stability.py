"""Additive stability primitives for Codex Relay Castor.

Implements bounded, pure, unit-testable guards without altering existing
tool schemas, cloud_rules thresholds, or active task loops:
1. Strict 400 rescue eligibility, global safety pause, and early-limit circuit breaker
2. Bounded rescue HANDOFF.md generator (<=24 user prompts, <=12 progress, <=80 paths)
3. Idempotent dispatch key & file-locked ledger (prevents duplicate rescue dispatches)
4. Handoff receipt verifier (rollout read + model reply confirmation)
5. Lightweight cached TCP upstream probe & desensitized last_upstream_error builder
"""

from __future__ import annotations

import datetime
import hashlib
import json
import socket
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from castor_platform import atomic_write_json, file_lock, read_json_file
from relay_guards import sanitize_handoff_text, strip_history_refs_and_notices

HANDOFF_STATUSES = (
    "handoff_pending",
    "handoff_confirmed",
    "delivery_unknown",
    "early_limit",
)

RESCUE_ELIGIBLE_ERROR_CLASSES = frozenset({"max_turns_100", "http_400_context_overflow"})
RESCUE_DENY_ERROR_CLASSES = frozenset(
    {
        "http_429_quota",
        "http_403_policy_or_review_block",
        "http_400_credential_block",
        "network_error",
        "cancelled",
        "auth_error",
    }
)

MAX_RESCUE_USER_PROMPTS = 24
MAX_RESCUE_PROGRESS = 12
MAX_RESCUE_PATHS = 80

_PROBE_LOCK = threading.Lock()
_PROBE_CACHE: Dict[Tuple[str, int], Tuple[float, Dict[str, Any]]] = {}


def _utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def compute_handoff_idempotency_key(chain_id: str, segment: int, handoff_sha256: str) -> str:
    raw = f"{str(chain_id).strip()}|{int(segment)}|{str(handoff_sha256).strip().lower()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def is_global_rescue_pause_error(error_text: str, err_class: Optional[str] = None) -> bool:
    """Return True only for platform risk/credential-leak/policy refusals (never ordinary 429/network)."""
    ec = str(err_class or "").strip().lower()
    if ec in ("http_403_policy_or_review_block", "http_400_credential_block"):
        return True
    low = (error_text or "").lower()
    if not low:
        return False
    # Explicitly exclude ordinary rate-limit / quota / transient network messages
    if any(k in low for k in ("429", "rate limit", "too many requests", "timeout", "connection reset", "econnreset")):
        return False
    risk_markers = (
        "请求已拦截",
        "风控",
        "违规",
        "密钥泄露",
        "account suspended",
        "policy violation",
        "content_policy",
        "credential",
    )
    return any(m in low for m in risk_markers)


def should_trigger_400_rescue(
    *,
    err_class: Optional[str],
    error_text: str = "",
    same_turn_failed: bool,
    is_auxiliary_request: bool = False,
    context_matches: bool = True,
    already_rescued_this_segment: bool = False,
    global_rescue_paused: bool = False,
    rescue_enabled: bool = True,
) -> Dict[str, Any]:
    """Strict all-conditions-required gate for automatic 400 rescue handoff."""
    ec = str(err_class or "").strip()
    if not rescue_enabled:
        return {"eligible": False, "reason": "rescue_disabled"}
    if global_rescue_paused or is_global_rescue_pause_error(error_text, ec):
        return {"eligible": False, "reason": "global_rescue_paused"}
    if is_auxiliary_request:
        return {"eligible": False, "reason": "auxiliary_request"}
    if not same_turn_failed:
        return {"eligible": False, "reason": "not_same_turn_failure"}
    if not context_matches:
        return {"eligible": False, "reason": "context_mismatch"}
    if already_rescued_this_segment:
        return {"eligible": False, "reason": "already_rescued"}
    if ec in RESCUE_DENY_ERROR_CLASSES:
        return {"eligible": False, "reason": f"denied_error_class:{ec}"}
    if ec not in RESCUE_ELIGIBLE_ERROR_CLASSES:
        return {"eligible": False, "reason": f"ineligible_error_class:{ec or 'none'}"}
    return {"eligible": True, "reason": ec}


def evaluate_rescue_circuit_breaker(
    *,
    successful_replies_in_segment: int,
    has_new_user_request: bool,
    err_class: Optional[str],
) -> Dict[str, Any]:
    """Stop rescue loops when a new segment hits another 400 before 3 successful replies."""
    ec = str(err_class or "").strip()
    if (
        ec in RESCUE_ELIGIBLE_ERROR_CLASSES
        and int(successful_replies_in_segment) < 3
        and not has_new_user_request
    ):
        return {"tripped": True, "status": "early_limit", "reason": "fewer_than_3_replies_before_400"}
    return {"tripped": False, "status": "ok", "reason": None}


def build_bounded_rescue_handoff(
    *,
    task_id: str,
    reason: str,
    user_prompts: Sequence[str],
    recent_progress: Sequence[str],
    touched_paths: Sequence[str],
    last_command: Optional[Dict[str, Any]] = None,
    next_steps: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Generate a bounded, desensitized 6-section rescue HANDOFF.md string + SHA-256."""
    cleaned_prompts = [p.strip()[:280] for p in user_prompts if isinstance(p, str) and p.strip()]
    if len(cleaned_prompts) > MAX_RESCUE_USER_PROMPTS:
        kept_prompts = [cleaned_prompts[0]] + cleaned_prompts[-(MAX_RESCUE_USER_PROMPTS - 1) :]
    else:
        kept_prompts = cleaned_prompts

    kept_progress = [p.strip()[:240] for p in recent_progress if isinstance(p, str) and p.strip()][-MAX_RESCUE_PROGRESS:]
    seen_paths: List[str] = []
    for raw_p in touched_paths:
        sp = str(raw_p).strip()
        if sp and sp not in seen_paths:
            seen_paths.append(sp)
        if len(seen_paths) >= MAX_RESCUE_PATHS:
            break

    lines = [
        "# 救援交接单（HANDOFF）",
        "",
        f"- 来源任务：`{task_id}`",
        f"- 触发原因：{reason}",
        "",
        "## 1. 用户目标与提问摘录",
    ]
    lines.extend(f"- {p}" for p in (kept_prompts or ["请延续上一任务目标并完成收尾验证。"]))

    lines.extend(["", "## 2. 涉及文件路径（去重有界）"])
    lines.extend(f"- `{p}`" for p in (seen_paths or ["待通过 git status --short 确认"]))

    lines.extend(["", "## 3. 最近进度"])
    lines.extend(f"- {p}" for p in (kept_progress or ["暂无额外进度记录"]))

    lines.extend(["", "## 4. 最近命令退出码"])
    if isinstance(last_command, dict) and last_command:
        cmd_s = str(last_command.get("command") or "").strip()[:180]
        rc = last_command.get("exit_code")
        ts = str(last_command.get("at") or _utc_now())
        lines.append(f"- `{cmd_s}` | exit_code={rc} | {ts}")
    else:
        lines.append("- 暂无命令记录")

    lines.extend(["", "## 5. 下一步指令"])
    steps = [s.strip()[:220] for s in (next_steps or []) if isinstance(s, str) and s.strip()][:5]
    if steps:
        lines.extend(f"- {s}" for s in steps)
    else:
        lines.append("- 请先核对 git status --short 与最近测试状态，继续完成剩余修改与定向验证。")

    lines.extend(
        [
            "",
            "## 6. 安全边界",
            "- 不包含原始工具输出、历史引用或任何凭据；继续修改时严禁写入真实令牌或过滤正则。",
        ]
    )

    raw_text = "\n".join(lines) + "\n"
    clean_text, r1 = sanitize_handoff_text(raw_text)
    clean_text, r2 = strip_history_refs_and_notices(clean_text)
    digest = hashlib.sha256(clean_text.encode("utf-8")).hexdigest()
    return {
        "text": clean_text,
        "sha256": digest,
        "redactions": r1 + r2,
        "stats": {
            "user_prompts": len(kept_prompts),
            "progress_items": len(kept_progress),
            "paths": len(seen_paths),
        },
    }


def verify_handoff_receipt(
    rollout_path: Path,
    *,
    expected_sha256: Optional[str] = None,
    marker_text: Optional[str] = None,
) -> Dict[str, Any]:
    """Verify from rollout JSONL that the new segment both read HANDOFF and got a model reply."""
    p = Path(rollout_path)
    if not p.is_file():
        return {"status": "handoff_pending", "read_confirmed": False, "model_replied": False, "reason": "rollout_missing"}

    norm_sha = (expected_sha256 or "").strip().lower()
    norm_marker = (marker_text or "").strip()
    read_confirmed = False
    model_replied = False

    try:
        with p.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                if norm_sha and norm_sha in line.lower():
                    read_confirmed = True
                elif norm_marker and norm_marker in line:
                    read_confirmed = True
                elif not norm_sha and not norm_marker and "HANDOFF.md" in line:
                    read_confirmed = True
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                if ev.get("type") == "token_usage_record":
                    model_replied = True
                elif ev.get("type") == "event_msg":
                    pt = (ev.get("payload") or {}).get("type")
                    if pt in ("token_count", "agent_message"):
                        model_replied = True
                elif ev.get("type") == "response_item":
                    pl = ev.get("payload") or {}
                    if pl.get("type") == "message" and pl.get("role") == "assistant":
                        model_replied = True
    except OSError:
        return {"status": "handoff_pending", "read_confirmed": False, "model_replied": False, "reason": "rollout_unreadable"}

    confirmed = read_confirmed and model_replied
    return {
        "status": "handoff_confirmed" if confirmed else "handoff_pending",
        "read_confirmed": read_confirmed,
        "model_replied": model_replied,
        "reason": "ok" if confirmed else ("missing_read" if not read_confirmed else "missing_reply"),
    }


def record_or_check_dispatch_ledger(
    state_root: Path,
    *,
    idempotency_key: str,
    source_task_id: str,
    target_task_id: str,
    handoff_sha256: str,
    status: str = "handoff_pending",
) -> Dict[str, Any]:
    """File-locked idempotent ledger to prevent duplicate rescue/handoff dispatches."""
    root = Path(state_root)
    ledger_path = root / "handoff_dispatch_ledger.json"
    lock_path = root / ".handoff_dispatch_ledger.lock"
    with file_lock(lock_path):
        data: Dict[str, Any] = {}
        if ledger_path.is_file():
            try:
                loaded = read_json_file(ledger_path)
                if isinstance(loaded, dict):
                    data = loaded
            except (OSError, ValueError):
                data = {}
        existing = data.get(idempotency_key)
        if isinstance(existing, dict):
            return {"duplicate": True, "entry": existing}
        entry = {
            "idempotency_key": idempotency_key,
            "source_task_id": source_task_id,
            "target_task_id": target_task_id,
            "handoff_sha256": handoff_sha256,
            "status": status if status in HANDOFF_STATUSES else "handoff_pending",
            "created_at": _utc_now(),
        }
        data[idempotency_key] = entry
        atomic_write_json(ledger_path, data)
        return {"duplicate": False, "entry": entry}


def probe_upstream_tcp(
    base_url: str,
    *,
    timeout_sec: float = 2.0,
    cache_ttl_sec: float = 30.0,
) -> Dict[str, Any]:
    """Lightweight cached TCP reachability probe (zero HTTP/auth/quota/turn side effects)."""
    parsed = urlsplit((base_url or "").strip())
    host = parsed.hostname
    if not host:
        return {"ok": False, "error": "invalid_base_url", "cached": False}
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    key = (host.lower(), int(port))
    now = time.monotonic()
    with _PROBE_LOCK:
        hit = _PROBE_CACHE.get(key)
        if hit is not None and (now - hit[0]) < cache_ttl_sec:
            out = dict(hit[1])
            out["cached"] = True
            return out

    started = time.monotonic()
    try:
        with socket.create_connection((host, int(port)), timeout=min(max(0.2, float(timeout_sec)), 3.0)):
            res = {
                "ok": True,
                "host": host,
                "port": int(port),
                "latency_ms": round((time.monotonic() - started) * 1000.0, 1),
                "error": None,
                "cached": False,
            }
    except OSError as exc:
        res = {
            "ok": False,
            "host": host,
            "port": int(port),
            "latency_ms": round((time.monotonic() - started) * 1000.0, 1),
            "error": str(exc)[:160],
            "cached": False,
        }
    with _PROBE_LOCK:
        _PROBE_CACHE[key] = (now, res)
    return res


def build_last_upstream_error(
    *,
    status_code: Optional[int],
    err_class: Optional[str],
    raw_message: str,
    occurred_at: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a desensitized, persistent upstream error snapshot so retries never hide root causes."""
    clean_msg, _ = sanitize_handoff_text(str(raw_message or "").strip())
    clean_msg, _ = strip_history_refs_and_notices(clean_msg)
    return {
        "status_code": int(status_code) if status_code is not None else None,
        "error_class": str(err_class or "unknown"),
        "summary": clean_msg[:360],
        "occurred_at": occurred_at or _utc_now(),
    }
