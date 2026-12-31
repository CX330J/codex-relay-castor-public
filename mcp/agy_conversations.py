"""Resolve Antigravity conversation links for Codex Relay Castor background tasks."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Optional, Tuple

RELAY_TOOLS = ("relay_dispatch", "relay_resume")
LAUNCH = re.compile(r"Tool is running as a background task with task id:\s*(\S+)")
WAKEUP = re.compile(r'Task id "([^"]+)"\s*$')
SENDER = re.compile(r"(?:^|\s)sender=(\S+)")
RESULT_FIELDS = {"task_id", "round", "status"}
RESULT_SIGNATURE = ("artifacts", "workdir", "relay_state", "agy_continuation")
RESULT_KEY = re.compile(r'"(task_id|round|status|artifacts|workdir|relay_state|agy_continuation)"\s*:')
RESULT_TASK = re.compile(r'"task_id"\s*:\s*"([^"]+)"')
RESULT_ROUND = re.compile(r'"round"\s*:\s*(\d+)(?=\s*(?:[,}]|$))')
DECODER = json.JSONDecoder()


def is_safe_task_id(value: Any) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and "\0" not in value
        and value not in (".", "..")
        and Path(value).name == value
    )


def sanitize_dispatch_task_id(raw: Any) -> Optional[str]:
    if not isinstance(raw, str) or not raw:
        return None
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", raw.strip()).strip("-.")[:80]
    return cleaned if is_safe_task_id(cleaned) else None


def relay_call_name(call: Any) -> Optional[str]:
    if not isinstance(call, dict) or not isinstance(name := call.get("name"), str):
        return None
    args = call.get("args")
    if name == "call_mcp_tool" and isinstance(args, dict) and args.get("ToolName") in RELAY_TOOLS:
        return args["ToolName"]
    return next((tool for tool in RELAY_TOOLS if name.endswith(tool)), None)


def call_task_id(call: dict) -> Optional[str]:
    args = call.get("args")
    if not isinstance(args, dict):
        return None
    if call.get("name") == "call_mcp_tool" and isinstance(args.get("Arguments"), dict):
        args = args["Arguments"]
    return sanitize_dispatch_task_id(args.get("task_id"))


def result_round(content: str, signature: Tuple[str, ...] = ()) -> Optional[Tuple[str, int]]:
    start = content.find("{")
    if start == -1:
        return None
    body = content[start:]
    try:
        result, _ = DECODER.raw_decode(body)
        keys = result.keys() if isinstance(result, dict) else set()
        task_id = result.get("task_id") if isinstance(result, dict) else None
        number = result.get("round") if isinstance(result, dict) else None
    except json.JSONDecodeError:
        keys = set(RESULT_KEY.findall(body)) if signature else set()
        task_m = RESULT_TASK.search(body)
        num_m = RESULT_ROUND.search(body)
        if not task_m or not num_m:
            return None
        task_id, number = task_m[1], int(num_m[1])
    except (ValueError, RecursionError):
        return None
    if signature and (not RESULT_FIELDS.issubset(keys) or not any(k in keys for k in signature)):
        return None
    if is_safe_task_id(task_id) and type(number) is int and number >= 1:
        return task_id, number
    return None


def completed_round(
    kind: Any,
    content: str,
    state: dict[str, Any],
    sync_signature: Tuple[str, ...] = RESULT_SIGNATURE,
) -> Optional[Tuple[str, int]]:
    if kind == "GENERIC":
        launch = LAUNCH.search(content)
        if launch:
            description = content.partition("Task Description:")[2]
            if any(tool in description for tool in RELAY_TOOLS):
                task = launch[1]
                state["bg_tasks"] = [x for x in state["bg_tasks"] if x != task][-49:] + [task]
        elif state.get("expect_sync_result"):
            return result_round(content, sync_signature)
    elif kind == "SYSTEM_MESSAGE":
        header, marker, body = content.partition("finished with result:")
        if marker:
            match = WAKEUP.search(header) or SENDER.search(header)
            if match:
                task = match[1]
                if task in state["bg_tasks"]:
                    state["bg_tasks"].remove(task)
                    return result_round(body)
                return result_round(body, RESULT_SIGNATURE)
    return None
