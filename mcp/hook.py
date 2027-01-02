#!/usr/bin/env python3
"""Antigravity PreInvocation hook for Codex Relay Castor.

Renders a concise Chinese wakeup banner via `metadata.user_markdown` when a background
`relay_dispatch` or `relay_resume` finishes, keeping model context ultra-light.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
from pathlib import Path
from typing import Any, Dict, List

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from agy_conversations import call_task_id, completed_round, is_safe_task_id, relay_call_name
from castor_platform import configure_stdio, default_state_root, file_lock
from telemetry import atomic_output, read_meta, record_conversation_id, utc_now

STATUS_ZH = {
    "completed": "已完成",
    "failed": "失败",
    "cancelled": "已取消",
    "interrupted": "已中断",
    "running": "运行中",
}
ACTION_ZH = {
    "resume_same_session": "需原会话继续",
    "handoff_new_session": "已切交接新段",
    "ready_for_accept": "达标可验收",
    "retry_after_429": "429 豁免待续",
    "degraded_quarantine_review": "⚠ 降智隔离·严禁直合并",
    "degraded_auto_restarted": "↻ 已秒级重开·原树已清",
    "degraded_reject_and_restart": "↻ 降智打回·清树重开",
    "degraded_retry_limit_reached": "⛔ 降智重开已达上限(8/8)",
    "passthrough": "原生透传",
}


def safe_cid(cid: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]+", "_", cid).strip("._")[:120] or "default"


def format_wakeup_markdown(task_id: str, meta: Dict[str, Any]) -> str:
    status = STATUS_ZH.get(str(meta.get("status") or ""), str(meta.get("status") or "未知"))
    model = meta.get("effective_model") or "默认模型"
    effort = meta.get("effective_reasoning_effort") or "默认档位"
    dur = meta.get("duration_seconds")
    dur_str = f"{dur:.1f}s" if isinstance(dur, (int, float)) else "-"
    pstate = meta.get("relay_state") or {}
    metrics = pstate.get("metrics") or {}
    action = ACTION_ZH.get(str((meta.get("agy_continuation") or {}).get("recommended_action") or ""), "查看结果")

    if pstate.get("active"):
        u = int(metrics.get("user_turns") or 0)
        a = int(metrics.get("assistant_turns") or 0)
        ctx_k = int(metrics.get("context_input_tokens") or 0) // 1000
        ctx_pct = metrics.get("context_percent_of_250k", 0)
        cache = metrics.get("cache_hit_ratio")
        cache_str = f" · 缓存 {int(cache * 100)}%" if isinstance(cache, (int, float)) else ""
        deg = meta.get("degradation") or pstate.get("degradation") or {}
        tp_str = ""
        if deg.get("degraded"):
            tp_str = f" | **⚠ 降智隔离 top_p={deg.get('min_top_p')}**"
        elif isinstance(deg.get("min_top_p"), (int, float)):
            tp_str = f" | top_p={deg.get('min_top_p')}"
        kw = pstate.get("matched_keyword") or "relay"
        seg = int(pstate.get("chain_segment") or 1)
        max_turns = int(((pstate.get("thresholds") or {}).get("hard_max_turns")) or 130)
        max_ctx_k = int(((pstate.get("thresholds") or {}).get("hard_max_context_tokens")) or 400000) // 1000
        return (
            f"> **[Codex Relay Castor · 自动唤醒]** `{task_id}`（{status} · 第 {seg} 段 · 命中 `{kw}`） | "
            f"`{model}` (`{effort}`) | 用户 **{u}/2** · 助手 **{a}/{max_turns}** | "
            f"上下文 **{ctx_k}K/{max_ctx_k}K ({ctx_pct}%)**{cache_str}{tp_str} | {dur_str} | 下一步：**{action}**"
        )

    return f"> **[Codex Relay Castor · 自动唤醒]** `{task_id}`（{status} · 原生透传） | `{model}` (`{effort}`) | {dur_str}"


def scan_transcript(stream: Any, state_root: Path, state: Dict[str, Any]) -> List[str]:
    newly_completed: Dict[tuple[str, int], int] = {}
    last_user_line = state["line_number"]
    stream.seek(state["transcript_offset"])

    for line in stream:
        if not line.endswith(b"\n"):
            break
        state["transcript_offset"] += len(line)
        state["line_number"] += 1
        try:
            step = json.loads(line)
        except ValueError:
            continue
        if not isinstance(step, dict):
            continue
        kind = step.get("type")
        content = step.get("content") if isinstance(step.get("content"), str) else ""

        if kind == "PLANNER_RESPONSE":
            state["expect_sync_result"] = False
            calls = step.get("tool_calls")
            if isinstance(calls, list):
                for call in calls:
                    tool = relay_call_name(call)
                    if tool:
                        state["expect_sync_result"] = True
                        tid = call_task_id(call)
                        if tid and state.get("conversation_id") and is_safe_task_id(tid):
                            try:
                                record_conversation_id(state_root, tid, state["conversation_id"])
                            except OSError:
                                pass
        elif kind == "USER_INPUT" and step.get("source") != "SYSTEM":
            state["expect_sync_result"] = False
            last_user_line = state["line_number"]
        else:
            completed = completed_round(kind, content, state)
            if not completed:
                continue
            tid, num = completed
            if state.get("conversation_id") and is_safe_task_id(tid):
                try:
                    record_conversation_id(state_root, tid, state["conversation_id"])
                except OSError:
                    pass
            if kind == "SYSTEM_MESSAGE":
                newly_completed.setdefault((tid, num), state["line_number"])

    banners: List[str] = []
    announced = state.setdefault("announced", {})
    for (tid, num), seen_line in newly_completed.items():
        if seen_line < last_user_line or num in announced.get(tid, []):
            continue
        meta = read_meta(state_root / "tasks" / tid / "meta.json")
        if not meta or meta.get("status") in ("starting", "running"):
            continue
        banners.append(format_wakeup_markdown(tid, meta))
        announced.setdefault(tid, []).append(num)
    return banners


def main() -> int:
    configure_stdio()
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return 0
    if not isinstance(payload, dict) or payload.get("hookEventName") not in (None, "PreInvocation"):
        return 0
    transcript_path = payload.get("transcriptPath")
    if not isinstance(transcript_path, str) or not transcript_path:
        return 0
    cid = str(payload.get("conversationId") or "")
    transcript = Path(transcript_path).expanduser()
    try:
        info = transcript.stat()
    except OSError:
        return 0
    if not stat.S_ISREG(info.st_mode):
        return 0

    state_root = default_state_root()
    hook_dir = state_root / "hook_state"
    hook_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(cid.encode("utf-8", "replace")).hexdigest()[:12]
    state_path = hook_dir / f"{safe_cid(cid)[:40]}~{digest}.json"

    with file_lock(state_path.with_suffix(".lock")):
        state = read_meta(state_path) or {}
        if (
            state.get("transcript_path") != transcript_path
            or state.get("transcript_ino") != info.st_ino
            or info.st_size < int(state.get("transcript_offset") or 0)
        ):
            state = {
                "conversation_id": cid,
                "transcript_path": transcript_path,
                "transcript_ino": info.st_ino,
                "transcript_offset": 0,
                "line_number": 0,
                "bg_tasks": [],
                "announced": state.get("announced", {}),
                "expect_sync_result": False,
            }
        with transcript.open("rb") as stream:
            banners = scan_transcript(stream, state_root, state)
        state["updated_at"] = utc_now()
        with atomic_output(state_path) as out:
            json.dump(state, out, ensure_ascii=False)

    if banners:
        sys.stdout.write(
            json.dumps(
                {
                    "injectSteps": [
                        {
                            "systemMessage": {
                                "systemMessage": "",
                                "metadata": {"user_markdown": "\n".join(banners)},
                            }
                        }
                    ]
                },
                ensure_ascii=False,
            )
            + "\n"
        )
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
