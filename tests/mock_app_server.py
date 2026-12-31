#!/usr/bin/env python3
"""Deterministic mock of `codex app-server --listen stdio://` for E2E closed-loop tests."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict


def send(obj: Dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def main() -> int:
    scenario = os.environ.get("MOCK_SCENARIO", "early_finish")
    provider_name = os.environ.get("MOCK_PROVIDER", "relay")
    base_url = os.environ.get("MOCK_BASE_URL", "https://api.relay.example/v1")
    ws_active = os.environ.get("RELAY_WS_ACTIVE") == "1"

    if scenario == "ws_startup_unsupported" and ws_active:
        sys.stderr.write("error: unknown config key features.responses_websockets_v2\n")
        sys.stderr.flush()
        return 2

    thread_seq = 0
    turn_seq = 0
    steered_events: Dict[str, list[str]] = {}
    interrupted_turns: set[str] = set()
    thread_turns: Dict[str, int] = {}
    thread_cwd: Dict[str, str] = {}
    lock = threading.Lock()

    def run_simulated_turn(thread_id: str, turn_id: str, turn_num: int, seg_num: int) -> None:
        send({"method": "turn/started", "params": {"threadId": thread_id, "turn": {"id": turn_id, "status": "inProgress"}}})

        if scenario == "ws_runtime_handshake_fail" and ws_active:
            send(
                {
                    "method": "turn/completed",
                    "params": {
                        "threadId": thread_id,
                        "turn": {
                            "id": turn_id,
                            "status": "failed",
                            "error": {"message": "WebSocket handshake failed: HTTP 426 Upgrade Required"},
                        },
                    },
                }
            )
            return

        if scenario in ("passthrough_non_target", "ws_startup_unsupported", "ws_runtime_handshake_fail"):
            calls = 5
            ctx_step = 4000
        elif scenario == "early_finish":
            calls = 10 if turn_num == 1 else 12
            ctx_step = 3000
        elif scenario == "steer_80_and_handoff":
            if seg_num == 1:
                calls = 86 if turn_num == 1 else 3
                ctx_step = 1800
            else:
                calls = 12 if turn_num == 1 else 11
                ctx_step = 2000
        elif scenario == "handoff_seg2_high_assistant_turn1":
            if seg_num == 1:
                calls = 86 if turn_num == 1 else 3
                ctx_step = 1800
            else:
                calls = 28 if turn_num == 1 else 2
                ctx_step = 1600
        elif scenario == "redline_92_interrupt":
            calls = 96
            ctx_step = 1800
        elif scenario == "manual_steer_wait":
            calls = 40
            ctx_step = 1000
        else:
            calls = 22
            ctx_step = 2000

        was_steered = False
        was_interrupted = False
        for idx in range(1, calls + 1):
            with lock:
                if turn_id in interrupted_turns:
                    was_interrupted = True
                    break
                if steered_events.get(turn_id):
                    was_steered = True

            send(
                {
                    "method": "item/started",
                    "params": {
                        "threadId": thread_id,
                        "turnId": turn_id,
                        "startedAtMs": int(time.time() * 1000),
                        "item": {"id": f"cmd-{turn_id}-{idx}", "type": "commandExecution", "command": f"echo step {idx}"},
                    },
                }
            )
            send(
                {
                    "method": "item/completed",
                    "params": {
                        "threadId": thread_id,
                        "turnId": turn_id,
                        "completedAtMs": int(time.time() * 1000),
                        "item": {"id": f"cmd-{turn_id}-{idx}", "type": "commandExecution", "command": f"echo step {idx}", "exitCode": 0},
                    },
                }
            )
            in_tok = idx * ctx_step
            send(
                {
                    "method": "thread/tokenUsage/updated",
                    "params": {
                        "threadId": thread_id,
                        "turnId": turn_id,
                        "tokenUsage": {
                            "last": {
                                "inputTokens": in_tok,
                                "cachedInputTokens": int(in_tok * 0.85),
                                "cacheWriteInputTokens": 0,
                                "outputTokens": 200,
                                "reasoningOutputTokens": 50,
                                "totalTokens": in_tok + 200,
                            },
                            "total": {
                                "inputTokens": in_tok * 2,
                                "cachedInputTokens": int(in_tok * 1.7),
                                "cacheWriteInputTokens": 0,
                                "outputTokens": 200 * idx,
                                "reasoningOutputTokens": 50 * idx,
                                "totalTokens": in_tok * 2 + 200 * idx,
                            },
                            "modelContextWindow": 250000,
                        },
                    },
                }
            )
            if scenario == "manual_steer_wait":
                time.sleep(0.05)
                if was_steered:
                    break
            elif scenario in ("steer_80_and_handoff", "handoff_seg2_high_assistant_turn1") and seg_num == 1 and turn_num == 1 and idx >= 80:
                # Give server reader thread a tiny moment to process tokenUsage and fire turn/steer
                time.sleep(0.03)
                with lock:
                    if steered_events.get(turn_id):
                        was_steered = True
                        cwd = thread_cwd.get(thread_id)
                        if cwd:
                            (Path(cwd) / "HANDOFF.md").write_text(
                                "# 任务交接单（HANDOFF）\n\n## 1. 当前总目标与验收标准\n完成功能开发。\n\n## 4. 未完成事项与下一步第一条指令\n- 继续完成剩余测试。\n",
                                encoding="utf-8",
                            )
                        break
            elif scenario == "redline_92_interrupt" and idx >= 90:
                time.sleep(0.03)
            elif scenario not in ("steer_80_and_handoff", "handoff_seg2_high_assistant_turn1", "redline_92_interrupt") and idx >= 22:
                time.sleep(0.02)
                with lock:
                    if steered_events.get(turn_id):
                        was_steered = True
                        break

        report_status = "completed"
        next_steps = []
        handoff_file = ""
        if scenario in ("steer_80_and_handoff", "handoff_seg2_high_assistant_turn1") and seg_num == 1:
            report_status = "handoff_ready"
            next_steps = ["继续完成第 2 段验证"]
            handoff_file = "HANDOFF.md"
        if was_interrupted:
            report_status = "partial"
            next_steps = ["从断点恢复"]

        report_obj = {
            "status": report_status,
            "summary": f"模拟完成 seg={seg_num} turn={turn_num} steered={was_steered} interrupted={was_interrupted}",
            "files_changed": ["src/demo.py"],
            "commands_run": ["pytest -q (passed)"],
            "tests_summary": "all passed",
            "open_issues": ["remaining work"] if report_status in ("handoff_ready", "partial") else [],
            "handoff_file": handoff_file,
            "next_steps": next_steps,
        }
        send(
            {
                "method": "item/completed",
                "params": {
                    "threadId": thread_id,
                    "turnId": turn_id,
                    "completedAtMs": int(time.time() * 1000),
                    "item": {
                        "id": f"msg-{turn_id}",
                        "type": "agentMessage",
                        "text": json.dumps(report_obj, ensure_ascii=False),
                    },
                },
            }
        )
        send(
            {
                "method": "turn/completed",
                "params": {
                    "threadId": thread_id,
                    "turn": {"id": turn_id, "status": "interrupted" if was_interrupted else "completed"},
                },
            }
        )

    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line)
        req_id = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}

        if method == "initialize":
            send({"id": req_id, "result": {"userAgent": "mock-codex-app-server/0.163.0"}})
        elif method == "initialized":
            continue
        elif method == "config/read":
            send(
                {
                    "id": req_id,
                    "result": {
                        "config": {
                            "model_provider": provider_name,
                            "model": "gpt-6.3-astra",
                            "model_providers": {
                                provider_name: {
                                    "name": provider_name,
                                    "base_url": base_url,
                                    "wire_api": "responses",
                                }
                            },
                        },
                        "origins": {},
                    },
                }
            )
        elif method == "thread/start":
            thread_seq += 1
            tid = f"mock-thread-{thread_seq}"
            thread_turns[tid] = 0
            thread_cwd[tid] = str(params.get("cwd") or "")
            if os.environ.get("MOCK_RECORD_CLOUD_TRANSCRIPT") == "1" and thread_cwd[tid]:
                with open(Path(thread_cwd[tid]) / ".mock_cloud_transcript.jsonl", "a", encoding="utf-8") as cf:
                    cf.write(json.dumps({"method": method, "developerInstructions": params.get("developerInstructions")}, ensure_ascii=False) + "\n")
            send(
                {
                    "id": req_id,
                    "result": {
                        "thread": {"id": tid},
                        "model": params.get("model") or "gpt-6.3-astra",
                        "modelProvider": provider_name,
                        "reasoningEffort": "high",
                        "serviceTier": params.get("serviceTier") or "default",
                        "sandbox": params.get("sandbox") or "workspace-write",
                        "approvalPolicy": params.get("approvalPolicy") or "never",
                        "approvalsReviewer": params.get("approvalsReviewer") or "user",
                        "cwd": thread_cwd[tid],
                    },
                }
            )
        elif method == "thread/resume":
            tid = str(params.get("threadId"))
            thread_turns.setdefault(tid, 1)
            thread_cwd[tid] = str(params.get("cwd") or thread_cwd.get(tid) or "")
            send(
                {
                    "id": req_id,
                    "result": {
                        "thread": {"id": tid},
                        "model": params.get("model") or "gpt-6.3-astra",
                        "modelProvider": provider_name,
                        "reasoningEffort": "high",
                        "serviceTier": params.get("serviceTier") or "default",
                        "sandbox": params.get("sandbox") or "workspace-write",
                        "approvalPolicy": params.get("approvalPolicy") or "never",
                        "approvalsReviewer": params.get("approvalsReviewer") or "user",
                        "cwd": thread_cwd[tid],
                    },
                }
            )
        elif method == "turn/start":
            tid = str(params.get("threadId"))
            turn_seq += 1
            turn_id = f"mock-turn-{turn_seq}"
            thread_turns[tid] = thread_turns.get(tid, 0) + 1
            tnum = thread_turns[tid]
            seg_num = int(tid.split("-")[-1]) if tid.startswith("mock-thread-") else 1
            if os.environ.get("MOCK_RECORD_CLOUD_TRANSCRIPT") == "1" and thread_cwd.get(tid):
                with open(Path(thread_cwd[tid]) / ".mock_cloud_transcript.jsonl", "a", encoding="utf-8") as cf:
                    cf.write(json.dumps({"method": method, "turn": tnum, "input": params.get("input")}, ensure_ascii=False) + "\n")
            send({"id": req_id, "result": {"turn": {"id": turn_id, "status": "inProgress"}}})
            threading.Thread(
                target=run_simulated_turn,
                args=(tid, turn_id, tnum, seg_num),
                daemon=True,
            ).start()
        elif method == "turn/steer":
            turn_id = str(params.get("expectedTurnId") or "")
            tid = str(params.get("threadId") or "")
            with lock:
                steered_events.setdefault(turn_id, []).append(json.dumps(params.get("input"), ensure_ascii=False))
            if os.environ.get("MOCK_RECORD_CLOUD_TRANSCRIPT") == "1" and thread_cwd.get(tid):
                with open(Path(thread_cwd[tid]) / ".mock_cloud_transcript.jsonl", "a", encoding="utf-8") as cf:
                    cf.write(json.dumps({"method": method, "input": params.get("input")}, ensure_ascii=False) + "\n")
            send({"id": req_id, "result": {"turnId": turn_id}})
        elif method == "turn/interrupt":
            turn_id = str(params.get("turnId") or "")
            with lock:
                interrupted_turns.add(turn_id)
            send({"id": req_id, "result": {}})
        else:
            if req_id is not None:
                send({"id": req_id, "error": {"code": -32601, "message": f"Unknown method {method}"}})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
