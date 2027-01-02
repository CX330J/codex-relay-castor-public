"""Unit tests for stability helpers borrowed from codex-pirten-gateway."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
MCP_DIR = ROOT / "mcp"
SCRIPTS_DIR = ROOT / "scripts"
for p in (str(MCP_DIR), str(SCRIPTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import castor_platform  # noqa: E402
import relay_guards  # noqa: E402
import topology_ui  # noqa: E402


def test_safe_env_expr_allowlist_and_fallback_masking() -> None:
    assert relay_guards.is_safe_env_expr('process.env.API_KEY')
    assert relay_guards.is_safe_env_expr('os.environ.get("MY_VAL")')
    assert relay_guards.is_safe_env_expr('std::env::var("MY_VAL")')
    assert relay_guards.is_safe_env_expr('$env:MY_VAL')
    assert not relay_guards.is_safe_env_expr('"literal_val"')
    assert not relay_guards.is_safe_env_expr('rawSecretValue123')

    # Env lookup inside secret assignment must NOT trigger secret findings
    env_line = 'token = os.environ.get("APP_VAL")'
    assert relay_guards.scan_secret_risks(env_line) == []

    # Fallback literal after `??` / `||` / `or` IS masked while keeping env lookup intact
    fallback_line = 'token = process.env.APP_VAL ?? "hardcoded_fb_999"\n'
    masked, cnt = relay_guards.mask_env_fallback_literals(fallback_line)
    assert cnt == 1
    assert 'process.env.APP_VAL' in masked
    assert 'hardcoded_fb_999' not in masked
    assert 'cfg_val' in masked


def test_strip_history_refs_and_copyright_notices() -> None:
    sample = (
        "// SPDX-License-Identifier: MIT\n"
        "// Copyright (c) 2027 Example Org\n"
        "keep this line\n"
        "see pirten_ref:v1_abc123 for context\n"
    )
    cleaned, count = relay_guards.strip_history_refs_and_notices(sample)
    assert count == 3
    assert "SPDX-License-Identifier" not in cleaned
    assert "Copyright (c)" not in cleaned
    assert "pirten_ref:v1_abc123" not in cleaned
    assert "[NOTICE_REDACTED]" in cleaned
    assert "[已移除历史引用]" in cleaned
    assert "keep this line" in cleaned


def test_safe_read_handoff_digest_checks_size_and_sha256(tmp_path: Path) -> None:
    ho = tmp_path / "HANDOFF.md"
    ho.write_text("# Handoff\nnext step: run tests\n", encoding="utf-8")
    info = relay_guards.safe_read_handoff_digest(ho)
    assert info is not None
    assert len(info["sha256"]) == 64
    assert "next step" in info["text"]

    # Oversized file must be rejected safely
    big = tmp_path / "BIG_HANDOFF.md"
    big.write_bytes(b"a" * (relay_guards.MAX_HANDOFF_BYTES + 10))
    assert relay_guards.safe_read_handoff_digest(big) is None


def test_strip_cross_model_encrypted_items_is_pure() -> None:
    items = [
        {"type": "message", "role": "user", "content": "hi"},
        {"type": "reasoning", "id": "r1", "encrypted_content": "abc", "model_family": "openai"},
        {"type": "reasoning", "id": "r2", "encrypted_content": "def", "model_family": "pirten"},
    ]
    kept, dropped = relay_guards.strip_cross_model_encrypted_items(items, target_family="pirten")
    assert dropped == 1
    assert len(kept) == 2
    assert kept[1]["id"] == "r2"
    # Original list untouched
    assert len(items) == 3


def test_atomic_write_json_retries_on_permission_error(tmp_path: Path) -> None:
    target = tmp_path / "state.json"
    calls = {"n": 0}
    real_replace = os.replace

    def flaky_replace(src: str | Path, dst: str | Path) -> None:
        calls["n"] += 1
        if calls["n"] < 3:
            raise PermissionError(13, "locked")
        real_replace(src, dst)

    with mock.patch("castor_platform.os.replace", side_effect=flaky_replace), mock.patch("castor_platform.time.sleep"):
        castor_platform.atomic_write_json(target, {"ok": True, "n": 42})

    assert calls["n"] == 3
    assert json.loads(target.read_text(encoding="utf-8")) == {"ok": True, "n": 42}


def test_topology_ui_build_state_pins_running_and_demotes_completed(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    (tasks / "t-done").mkdir(parents=True)
    (tasks / "t-run").mkdir(parents=True)
    (tasks / "t-done" / "meta.json").write_text(
        json.dumps(
            {
                "task_id": "t-done",
                "title": "done task",
                "status": "completed",
                "chain_id": "c-done",
                "chain_segment": 2,
                "updated_at": "2027-01-02T09:00:00Z",
                "relay_state": {"metrics": {"assistant_turns": 40, "tool_calls": 35, "context_input_tokens": 80000}},
                "segments": [{"segment": 1, "assistant_turns": 30, "context_input_tokens": 60000}],
            }
        ),
        encoding="utf-8",
    )
    (tasks / "t-run" / "meta.json").write_text(
        json.dumps(
            {
                "task_id": "t-run",
                "title": "active task",
                "status": "running",
                "chain_id": "c-run",
                "chain_segment": 1,
                "updated_at": "2027-01-02T08:00:00Z",
                "relay_state": {"metrics": {"assistant_turns": 20, "tool_calls": 18, "context_input_tokens": 45000}},
            }
        ),
        encoding="utf-8",
    )
    snap = topology_ui.build_topology_state(tmp_path, limit=10)
    assert snap["read_only"] is True
    assert snap["summary"]["running"] == 1
    assert snap["summary"]["completed"] == 1
    # Running task must be pinned first even with older updated_at
    assert snap["tasks"][0]["task_id"] == "t-run"
    assert snap["chains"][0]["chain_id"] == "c-run"
