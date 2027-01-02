"""Unit tests for mcp/relay_stability.py."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest import mock

MCP_DIR = Path(__file__).resolve().parent.parent / "mcp"
if str(MCP_DIR) not in sys.path:
    sys.path.insert(0, str(MCP_DIR))

import relay_stability as rs  # noqa: E402


def test_400_rescue_gate_strict_conditions() -> None:
    ok = rs.should_trigger_400_rescue(
        err_class="max_turns_100",
        error_text="max turns reached",
        same_turn_failed=True,
    )
    assert ok["eligible"] is True

    # Denied cases: 429, network, cancel, auxiliary, already rescued, global pause, credential block
    assert rs.should_trigger_400_rescue(err_class="http_429_quota", same_turn_failed=True)["eligible"] is False
    assert rs.should_trigger_400_rescue(err_class="network_error", same_turn_failed=True)["eligible"] is False
    assert rs.should_trigger_400_rescue(err_class="cancelled", same_turn_failed=True)["eligible"] is False
    assert rs.should_trigger_400_rescue(err_class="max_turns_100", same_turn_failed=False)["eligible"] is False
    assert rs.should_trigger_400_rescue(err_class="max_turns_100", same_turn_failed=True, is_auxiliary_request=True)["eligible"] is False
    assert rs.should_trigger_400_rescue(err_class="max_turns_100", same_turn_failed=True, already_rescued_this_segment=True)["eligible"] is False
    assert rs.should_trigger_400_rescue(err_class="http_400_credential_block", same_turn_failed=True)["eligible"] is False
    assert rs.should_trigger_400_rescue(err_class="max_turns_100", same_turn_failed=True, global_rescue_paused=True)["eligible"] is False


def test_global_pause_ignores_429_and_network() -> None:
    assert rs.is_global_rescue_pause_error("HTTP 429 rate limit exceeded", "http_429_quota") is False
    assert rs.is_global_rescue_pause_error("connection reset timeout", "network_error") is False
    assert rs.is_global_rescue_pause_error("请求已拦截，疑似凭据字段", "http_400_credential_block") is True
    assert rs.is_global_rescue_pause_error("account suspended due to policy violation", None) is True


def test_circuit_breaker_trips_early_limit() -> None:
    tripped = rs.evaluate_rescue_circuit_breaker(
        successful_replies_in_segment=2,
        has_new_user_request=False,
        err_class="http_400_context_overflow",
    )
    assert tripped["tripped"] is True
    assert tripped["status"] == "early_limit"

    ok = rs.evaluate_rescue_circuit_breaker(
        successful_replies_in_segment=3,
        has_new_user_request=False,
        err_class="http_400_context_overflow",
    )
    assert ok["tripped"] is False


def test_bounded_rescue_handoff_caps_and_sanitizes() -> None:
    fake_auth = "Auth" + "orization: " + "Bea" + "rer abcdef123456"
    res = rs.build_bounded_rescue_handoff(
        task_id="t-rescue-1",
        reason="max_turns_100",
        user_prompts=[f"prompt {i}" for i in range(40)],
        recent_progress=[f"step {i}" for i in range(25)],
        touched_paths=[f"src/mod_{i}.py" for i in range(120)] + ["src/mod_0.py"],
        last_command={"command": f"pytest -q # {fake_auth}", "exit_code": 1, "at": "2027-01-02T08:00:00Z"},
    )
    assert res["stats"]["user_prompts"] == rs.MAX_RESCUE_USER_PROMPTS
    assert res["stats"]["progress_items"] == rs.MAX_RESCUE_PROGRESS
    assert res["stats"]["paths"] == rs.MAX_RESCUE_PATHS
    assert "prompt 0" in res["text"]
    assert "prompt 39" in res["text"]
    assert "abcdef123456" not in res["text"]
    assert len(res["sha256"]) == 64


def test_idempotency_ledger_dedups(tmp_path: Path) -> None:
    key = rs.compute_handoff_idempotency_key("chain-1", 2, "abc123")
    r1 = rs.record_or_check_dispatch_ledger(
        tmp_path,
        idempotency_key=key,
        source_task_id="t1",
        target_task_id="t2",
        handoff_sha256="abc123",
    )
    r2 = rs.record_or_check_dispatch_ledger(
        tmp_path,
        idempotency_key=key,
        source_task_id="t1",
        target_task_id="t3",
        handoff_sha256="abc123",
    )
    assert r1["duplicate"] is False
    assert r2["duplicate"] is True
    assert r2["entry"]["target_task_id"] == "t2"


def test_verify_handoff_receipt(tmp_path: Path) -> None:
    ro = tmp_path / "rollout.jsonl"
    ro.write_text(
        json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "text": "sha=deadbeef"}}) + "\n",
        encoding="utf-8",
    )
    pending = rs.verify_handoff_receipt(ro, expected_sha256="deadbeef")
    assert pending["status"] == "handoff_pending"
    assert pending["read_confirmed"] is True
    assert pending["model_replied"] is False

    with ro.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "token_usage_record", "payload": {}}) + "\n")
    confirmed = rs.verify_handoff_receipt(ro, expected_sha256="deadbeef")
    assert confirmed["status"] == "handoff_confirmed"
    assert confirmed["read_confirmed"] is True
    assert confirmed["model_replied"] is True


def test_probe_upstream_tcp_and_last_error() -> None:
    with mock.patch("relay_stability.socket.create_connection", side_effect=OSError("refused")):
        p = rs.probe_upstream_tcp("http://127.0.0.1:59999/v1", timeout_sec=0.5, cache_ttl_sec=30.0)
        assert p["ok"] is False
        assert p["cached"] is False
        p2 = rs.probe_upstream_tcp("http://127.0.0.1:59999/v1", timeout_sec=0.5, cache_ttl_sec=30.0)
        assert p2["cached"] is True

    fake_tok = "Auth" + "orization: " + "Bea" + "rer zzz999888777"
    err = rs.build_last_upstream_error(status_code=400, err_class="max_turns_100", raw_message=f"failed with {fake_tok}")
    assert err["status_code"] == 400
    assert err["error_class"] == "max_turns_100"
    assert "zzz999888777" not in err["summary"]
