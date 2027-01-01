"""Tests for graceful tool-drain window before sending turn/interrupt."""

from __future__ import annotations

import queue
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MCP_DIR = ROOT / "mcp"
if str(MCP_DIR) not in sys.path:
    sys.path.insert(0, str(MCP_DIR))

from codex_runtime import CodexAppServerClient  # noqa: E402


class _FakeClient(CodexAppServerClient):
    """Minimal in-memory CodexAppServerClient stub without spawning a process."""

    def __init__(self, notes):
        self._notifications = queue.Queue()
        self._closed = threading.Event()
        self.interrupt_calls = []
        self.proc = None
        for n in notes:
            self._notifications.put(n)

    def request(self, method, params=None, timeout=60.0):
        if method == "turn/start":
            return {"turn": {"id": "turn-1"}}
        return {}

    def turn_interrupt(self, *, thread_id: str, turn_id: str):
        self.interrupt_calls.append((time.monotonic(), thread_id, turn_id))
        self._notifications.put(
            {"method": "turn/completed", "params": {"threadId": thread_id, "turn": {"id": turn_id, "status": "interrupted"}}}
        )
        return {}


def test_guard_interrupt_waits_for_inflight_tool_completion():
    notes = [
        {"method": "item/started", "params": {"threadId": "th-1", "item": {"id": "tool-1", "type": "commandExecution"}}},
        {
            "method": "thread/tokenUsage/updated",
            "params": {
                "threadId": "th-1",
                "tokenUsage": {"last": {"input_tokens": 1000}, "total": {"input_tokens": 1000}},
            },
        },
        {"method": "item/completed", "params": {"threadId": "th-1", "item": {"id": "tool-1", "type": "commandExecution"}}},
    ]
    client = _FakeClient(notes)
    res = client.run_turn(
        thread_id="th-1",
        prompt_text="hi",
        cwd=ROOT,
        on_token_usage=lambda _u, _tid: {"action": "interrupt", "reason": "redline_guard"},
        interrupt_tool_grace_sec=5.0,
    )
    assert res.status == "interrupted"
    assert res.interrupted_by_guard is True
    assert res.interrupt_reason == "redline_guard"
    assert res.tool_calls_started == 1
    assert res.tool_calls_completed == 1
    assert len(client.interrupt_calls) == 1


def test_guard_interrupt_fires_after_grace_timeout_if_tool_hangs():
    notes = [
        {"method": "item/started", "params": {"threadId": "th-1", "item": {"id": "tool-hang", "type": "commandExecution"}}},
        {
            "method": "thread/tokenUsage/updated",
            "params": {
                "threadId": "th-1",
                "tokenUsage": {"last": {"input_tokens": 1000}, "total": {"input_tokens": 1000}},
            },
        },
    ]
    client = _FakeClient(notes)
    t0 = time.monotonic()
    res = client.run_turn(
        thread_id="th-1",
        prompt_text="hi",
        cwd=ROOT,
        on_token_usage=lambda _u, _tid: {"action": "interrupt", "reason": "gateway_rotate_required"},
        interrupt_tool_grace_sec=0.3,
    )
    elapsed = time.monotonic() - t0
    assert elapsed >= 0.25
    assert res.status == "interrupted"
    assert res.interrupted_by_guard is True
    assert len(client.interrupt_calls) == 1


def test_cancel_waits_for_inflight_tool_then_completes_cancel():
    notes = [
        {"method": "item/started", "params": {"threadId": "th-1", "item": {"id": "tool-2", "type": "commandExecution"}}},
        {"method": "item/completed", "params": {"threadId": "th-1", "item": {"id": "tool-2", "type": "commandExecution"}}},
    ]
    client = _FakeClient(notes)
    cancel = threading.Event()
    cancel.set()
    res = client.run_turn(
        thread_id="th-1",
        prompt_text="hi",
        cwd=ROOT,
        cancel_event=cancel,
        interrupt_tool_grace_sec=5.0,
    )
    assert res.status == "cancelled"
    assert res.tool_calls_started == 1
    assert res.tool_calls_completed == 1
    assert len(client.interrupt_calls) == 1
