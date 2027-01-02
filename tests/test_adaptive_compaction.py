"""Tests for extensible per-provider adaptive native compaction & local passive detection."""

from __future__ import annotations

import copy
import http.client
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Dict, List

import pytest

MCP_DIR = Path(__file__).resolve().parent.parent / "mcp"
if str(MCP_DIR) not in sys.path:
    sys.path.insert(0, str(MCP_DIR))

import relay_engine
import telemetry
import top_p_monitor


def _base_settings() -> Dict[str, Any]:
    cfg = copy.deepcopy(telemetry.DEFAULT_SETTINGS)
    # Explicitly test adaptive mode in this suite (global default is now force_off)
    cfg["compaction_mode"] = "adaptive"
    cfg["provider_compaction_profiles"]["relay_compat"]["supports_compaction"] = True
    return cfg


def test_resolve_compaction_policy_direct_relay_strict_and_relay_compat() -> None:
    settings = _base_settings()

    p_pol = relay_engine.resolve_compaction_policy(
        settings=settings,
        model_name="relay_strict/gpt-6.3-astra",
    )
    assert p_pol["supports_compaction"] is False
    assert p_pol["auto_compact_token_limit"] == 999999
    assert p_pol["skip_context_handoff"] is False
    assert p_pol["steer_context_tokens"] == 320000
    assert p_pol["hard_interrupt_context_tokens"] == 368000
    assert p_pol["hard_max_turns"] == 130
    assert p_pol["steer_handoff_turns"] == 104
    assert p_pol["hard_interrupt_turns"] == 120
    assert p_pol["steer_handoff_calls"] == 112
    assert p_pol["hard_interrupt_calls"] == 129
    assert p_pol["hard_max_calls"] == 140

    x_pol = relay_engine.resolve_compaction_policy(
        settings=settings,
        model_name="relay_compat-2/gpt-6.3-astra",
    )
    assert x_pol["supports_compaction"] is True
    assert x_pol["context_window"] == 272000
    assert x_pol["auto_compact_token_limit"] == 235000
    assert x_pol["skip_context_handoff"] is True
    assert x_pol["hard_interrupt_context_tokens"] == 258000
    assert x_pol["steer_handoff_turns"] == 104
    assert x_pol["hard_interrupt_turns"] == 120

    g_pol = relay_engine.resolve_compaction_policy(
        settings=settings,
        model_name="gateway-gemini/custom-gemini/gemini-4-neon-high",
    )
    assert g_pol["supports_compaction"] is False
    assert g_pol["skip_context_handoff"] is False
    assert g_pol["context_window"] == 1000000
    assert g_pol["steer_context_tokens"] == 800000
    assert g_pol["hard_interrupt_context_tokens"] == 850000

    # Gemini / Neon models must bypass all degradation detectors (no top_p, no shadow_no_top_p)
    g_deg = relay_engine.evaluate_provider_degradation(
        settings=settings,
        model_name="gateway-gemini/custom-gemini/gemini-4-neon-high",
        top_p_signal={"observations": 0, "degraded": False},
        reasoning_depth={"samples": 20, "avg_reasoning_tokens": 0, "median_reasoning_tokens": 0, "zero_ratio": 1.0},
    )
    assert g_deg["detector"] == "disabled"
    assert g_deg["suspected_degraded"] is False
    assert g_deg["enforced_degraded"] is False


def test_resolve_compaction_policy_mixed_pool_and_passive_header_override() -> None:
    settings = _base_settings()

    # Before first response header on a mixed pool: stays adaptive with 346K auto-compact
    unk = relay_engine.resolve_compaction_policy(
        settings=settings,
        model_name="group/auto-gpt-6-3-astra",
    )
    assert unk["supports_compaction"] is None
    assert unk["auto_compact_token_limit"] == 346000
    assert unk["skip_context_handoff"] is True

    # Local X-Gateway-Via identifies relay_strict -> immediately enforces 320K/368K handoff
    via_relay_strict = relay_engine.resolve_compaction_policy(
        settings=settings,
        model_name="group/auto-gpt-6-3-astra",
        observed_provider="relay_strict",
    )
    assert via_relay_strict["supports_compaction"] is False
    assert via_relay_strict["skip_context_handoff"] is False
    assert via_relay_strict["steer_context_tokens"] == 320000
    assert via_relay_strict["hard_interrupt_context_tokens"] == 368000

    # Local X-Gateway-Via identifies relay_compat-2 -> keeps 272K / 235K compact / 258K redline
    via_relay_compat = relay_engine.resolve_compaction_policy(
        settings=settings,
        model_name="group/auto-gpt-6-3-astra",
        observed_provider="relay_compat-2",
    )
    assert via_relay_compat["supports_compaction"] is True
    assert via_relay_compat["context_window"] == 272000
    assert via_relay_compat["skip_context_handoff"] is True
    assert via_relay_compat["hard_interrupt_context_tokens"] == 258000

    # Runtime /responses/compact 400 fallback overrides even an unknown pool to unsupported
    fallback_400 = relay_engine.resolve_compaction_policy(
        settings=settings,
        model_name="group/codexcli",
        observed_capability="unsupported",
    )
    assert fallback_400["supports_compaction"] is False
    assert fallback_400["skip_context_handoff"] is False
    assert fallback_400["steer_context_tokens"] == 320000


def test_resolve_compaction_policy_extensible_future_provider_large_context() -> None:
    settings = _base_settings()
    settings["provider_compaction_profiles"]["future-relay"] = {
        "supports_compaction": True,
        "context_window": 500000,
    }
    pol = relay_engine.resolve_compaction_policy(
        settings=settings,
        model_name="group/codexcli",
        observed_provider="future-relay",
    )
    assert pol["supports_compaction"] is True
    assert pol["context_window"] == 500000
    assert pol["auto_compact_token_limit"] == int(500000 * 0.865)
    assert pol["hard_interrupt_context_tokens"] == int(500000 * 0.95)
    assert pol["skip_context_handoff"] is True


def test_developer_instructions_allow_compaction_toggle() -> None:
    th = _base_settings()["thresholds"]
    no_compact = relay_engine.build_relay_developer_instructions(th, allow_compaction=False)
    yes_compact = relay_engine.build_relay_developer_instructions(th, allow_compaction=True)
    assert "/compact" in no_compact
    assert "/compact" not in yes_compact


def test_evaluate_session_state_respects_relay_compat_compaction_within_130_turns(tmp_path: Path) -> None:
    settings = _base_settings()
    pinfo = {"active": True, "mode": "force_on", "provider_name": "gateway", "base_url": "http://127.0.0.1:3425/v1"}

    # RELAY_COMPAT at 210K tokens and 40 turns: should NOT force handoff_new_session
    x_pol = relay_engine.resolve_compaction_policy(settings=settings, observed_provider="relay_compat-2")
    rs_x, cont_x = relay_engine.evaluate_session_state(
        provider_info=pinfo,
        settings=settings,
        metrics={"user_turns": 2, "assistant_turns": 40, "context_input_tokens": 210000},
        report={"status": "partial", "next_steps": ["continue"]},
        status="completed",
        error_text="",
        task_id="t-relay_compat",
        chain_id="c-1",
        chain_segment=1,
        effective_workdir=tmp_path,
        worktree_info={},
        inherited_model="group/auto-gpt-6-3-astra",
        inherited_effort="xhigh",
        inherited_service_tier=None,
        compaction_policy=x_pol,
    )
    assert cont_x["recommended_action"] == "resume_same_session"
    assert rs_x["compliance"]["approaching_handoff"] is False
    assert rs_x["compaction"]["supports_compaction"] is True

    # RELAY_COMPAT at 115 turns (approaching 130-turn limit): MUST handoff_new_session
    _, cont_x_turns = relay_engine.evaluate_session_state(
        provider_info=pinfo,
        settings=settings,
        metrics={"user_turns": 2, "assistant_turns": 115, "context_input_tokens": 90000},
        report={"status": "partial", "next_steps": ["continue"]},
        status="completed",
        error_text="",
        task_id="t-relay_compat-115",
        chain_id="c-1",
        chain_segment=1,
        effective_workdir=tmp_path,
        worktree_info={},
        inherited_model="group/auto-gpt-6-3-astra",
        inherited_effort="xhigh",
        inherited_service_tier=None,
        compaction_policy=x_pol,
    )
    assert cont_x_turns["recommended_action"] == "handoff_new_session"

    # RELAY_STRICT at 345K tokens and 40 turns: MUST handoff_new_session
    p_pol = relay_engine.resolve_compaction_policy(settings=settings, observed_provider="relay_strict")
    _, cont_p = relay_engine.evaluate_session_state(
        provider_info=pinfo,
        settings=settings,
        metrics={"user_turns": 2, "assistant_turns": 40, "context_input_tokens": 345000},
        report={"status": "partial", "next_steps": ["continue"]},
        status="completed",
        error_text="",
        task_id="t-relay_strict",
        chain_id="c-2",
        chain_segment=1,
        effective_workdir=tmp_path,
        worktree_info={},
        inherited_model="group/auto-gpt-6-3-astra",
        inherited_effort="xhigh",
        inherited_service_tier=None,
        compaction_policy=p_pol,
    )
    assert cont_p["recommended_action"] == "handoff_new_session"


def test_passive_proxy_reads_local_gateway_header_and_compact_status_without_modifying_request(tmp_path: Path) -> None:
    received_headers: List[Dict[str, str]] = []

    class FakeGatewayHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            _ = self.rfile.read(length) if length > 0 else b""
            received_headers.append({k.lower(): v for k, v in self.headers.items()})

            if self.path.endswith("/responses/compact"):
                if self.headers.get("x-test-mode") == "fail":
                    body = json.dumps({"error": {"message": "context compaction unsupported"}}).encode("utf-8")
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("X-Gateway-Via", "relay_strict/gpt-6.3-astra")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                body = json.dumps({"id": "cmp_123", "output": []}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("X-Gateway-Via", "relay_compat-2/gpt-6.3-astra")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            sse = b'data: {"type":"response.created","response":{"id":"resp_1","model":"group/auto-gpt-6-3-astra","top_p":1.0}}\n\ndata: [DONE]\n\n'
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("X-Gateway-Via", "relay_compat-2/gpt-6.3-astra")
            self.send_header("Content-Length", str(len(sse)))
            self.end_headers()
            self.wfile.write(sse)

    upstream = HTTPServer(("127.0.0.1", 0), FakeGatewayHandler)
    up_port = upstream.server_address[1]
    t = threading.Thread(target=upstream.serve_forever, daemon=True)
    t.start()

    proxy = top_p_monitor.PassiveTopPProxy(f"http://127.0.0.1:{up_port}/v1", tmp_path)
    proxy_port = proxy.start()
    try:
        # 1. Normal /responses call -> passively detects relay_compat-2 from local X-Gateway-Via response header
        conn = http.client.HTTPConnection("127.0.0.1", proxy_port, timeout=5)
        conn.request(
            "POST",
            "/__relay_tid/task-x/v1/responses",
            body=json.dumps({"model": "group/auto-gpt-6-3-astra"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        _ = resp.read()
        conn.close()
        assert resp.status == 200
        # Ensure ZERO synthetic gateway/relay headers were injected into outgoing request
        assert all("gateway" not in k and "relay" not in k for k in received_headers[-1].keys())

        st_x = proxy.get_task_compaction_state("task-x")
        assert st_x["provider"] == "relay_compat-2"
        assert st_x["capability"] == "unknown"

        # 2. Native /responses/compact returns 200 -> capability flips to supported
        conn = http.client.HTTPConnection("127.0.0.1", proxy_port, timeout=5)
        conn.request(
            "POST",
            "/__relay_tid/task-x/v1/responses/compact",
            body=json.dumps({"model": "group/auto-gpt-6-3-astra"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        _ = resp.read()
        conn.close()
        assert resp.status == 200
        st_x2 = proxy.get_task_compaction_state("task-x")
        assert st_x2["capability"] == "supported"
        assert st_x2["compaction_count"] == 1

        # 3. /responses/compact returns 400 on another task -> capability flips to unsupported
        conn = http.client.HTTPConnection("127.0.0.1", proxy_port, timeout=5)
        conn.request(
            "POST",
            "/__relay_tid/task-p/v1/responses/compact",
            body=json.dumps({"model": "group/auto-gpt-6-3-astra"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Test-Mode": "fail"},
        )
        resp = conn.getresponse()
        _ = resp.read()
        conn.close()
        assert resp.status == 400
        st_p = proxy.get_task_compaction_state("task-p")
        assert st_p["provider"] == "relay_strict"
        assert st_p["capability"] == "unsupported"
    finally:
        proxy.stop()
        upstream.shutdown()
        upstream.server_close()


def test_ws_sniffer_captures_response_created_metadata_without_top_p() -> None:
    observed: List[Dict[str, Any]] = []
    sniffer = top_p_monitor.WebSocketFrameSniffer(observed.append)

    # Simulate a RELAY_COMPAT response.created frame with NO top_p field at all
    payload = json.dumps(
        {
            "type": "response.created",
            "response": {
                "id": "resp_05381348db7c0c8c016b35bbe5e57487d0851efa71bb0215a3",
                "model": "group/auto-gpt-6-3-astra",
                "service_tier": "default",
                "reasoning": {"effort": "medium", "summary": "auto"},
                "max_output_tokens": 16384,
            },
        }
    ).encode("utf-8")
    # Build unmasked RFC 6455 server text frame (FIN=1, opcode=0x1)
    n = len(payload)
    header = bytes([0x81, 126, (n >> 8) & 0xFF, n & 0xFF])
    sniffer.feed(header + payload)

    assert len(observed) == 1
    ev = observed[0]
    assert "top_p" not in ev
    assert ev["id"] == "resp_05381348db7c0c8c016b35bbe5e57487d0851efa71bb0215a3"
    assert ev["resp_reasoning_effort"] == "medium"
    assert ev["service_tier"] == "default"
    assert ev["max_output_tokens"] == 16384
    assert ev["event_type"] == "response.created"


def test_provider_bound_compat_t1_t2_shadow_mode_never_forces_exit() -> None:
    settings = _base_settings()
    valid_rid = "resp_05381348db7c0c8c016b35bbe5e57487d0851efa71bb0215a3"
    assert len(valid_rid) == 55

    # 1. Healthy RELAY_COMPAT session -> clean
    ok = relay_engine.evaluate_provider_degradation(
        settings=settings,
        provider_name="relay_compat-2",
        requested_effort="xhigh",
        metadata_signals={"response_ids_seen": [valid_rid], "echoed_efforts": ["xhigh"]},
        reasoning_depth={"samples": 20, "avg_reasoning_tokens": 180.0, "median_reasoning_tokens": 64.0, "zero_reasoning_ratio": 0.1},
    )
    assert ok["detector"] == "compat_t1_t2"
    assert ok["shadow_mode"] is True
    assert ok["enforce"] is False
    assert ok["suspected_degraded"] is False
    assert ok["enforced_degraded"] is False

    # 2. T1 responseId anomaly (29-char resp_1...) -> shadow suspected, NEVER enforced
    t1_id = relay_engine.evaluate_provider_degradation(
        settings=settings,
        provider_name="relay_compat-2",
        requested_effort="xhigh",
        metadata_signals={"response_ids_seen": ["resp_1shortid1234567890123456"]},
        reasoning_depth={"samples": 3, "avg_reasoning_tokens": 200.0, "median_reasoning_tokens": 80.0, "zero_reasoning_ratio": 0.0},
    )
    assert t1_id["t1_response_id_anomaly"] is True
    assert t1_id["suspected_degraded"] is True
    assert t1_id["would_trigger_action"] is True
    assert t1_id["enforced_degraded"] is False

    # 3. T1 effort downgrade (xhigh requested -> low echoed) -> shadow suspected, NEVER enforced
    t1_eff = relay_engine.evaluate_provider_degradation(
        settings=settings,
        provider_name="relay_compat-2",
        requested_effort="xhigh",
        metadata_signals={"response_ids_seen": [valid_rid], "echoed_efforts": ["low"]},
        reasoning_depth={"samples": 2, "avg_reasoning_tokens": 150.0, "median_reasoning_tokens": 70.0, "zero_reasoning_ratio": 0.0},
    )
    assert t1_eff["t1_effort_downgrade"] is True
    assert t1_eff["suspected_degraded"] is True
    assert t1_eff["enforced_degraded"] is False

    # 4. T2 shallow reasoning under min_samples (5 < 12) -> does NOT trigger early false positive
    t2_early = relay_engine.evaluate_provider_degradation(
        settings=settings,
        provider_name="relay_compat-2",
        metadata_signals={"response_ids_seen": [valid_rid]},
        reasoning_depth={"samples": 5, "avg_reasoning_tokens": 20.0, "median_reasoning_tokens": 10.0, "zero_reasoning_ratio": 0.6},
    )
    assert t2_early["t2_shallow_reasoning"] is False
    assert t2_early["suspected_degraded"] is False

    # 5. T2 shallow reasoning at 15 samples -> shadow suspected, NEVER enforced
    t2_hit = relay_engine.evaluate_provider_degradation(
        settings=settings,
        provider_name="relay_compat-2",
        metadata_signals={"response_ids_seen": [valid_rid]},
        reasoning_depth={"samples": 15, "avg_reasoning_tokens": 35.0, "median_reasoning_tokens": 15.0, "zero_reasoning_ratio": 0.5},
    )
    assert t2_hit["t2_shallow_reasoning"] is True
    assert t2_hit["suspected_degraded"] is True
    assert t2_hit["enforced_degraded"] is False

    # 6. RELAY_STRICT remains strictly bound to top_p detector with enforce=True
    p_hit = relay_engine.evaluate_provider_degradation(
        settings=settings,
        provider_name="relay_strict",
        top_p_signal={"degraded": True, "min_top_p": 0.98},
        metadata_signals={"response_ids_seen": ["resp_1shortid1234567890123456"]},
    )
    assert p_hit["detector"] == "top_p"
    assert p_hit["enforce"] is True
    assert p_hit["t1_response_id_anomaly"] is False
    assert p_hit["enforced_degraded"] is True


def test_unknown_provider_compact_error_auto_learns_without_overriding_relay_strict_or_relay_compat(tmp_path: Path) -> None:
    settings = _base_settings()

    # 1. Unknown provider `keyruo` fails /responses/compact with 400 -> persisted locally
    top_p_monitor.record_learned_compaction_provider(
        tmp_path,
        "keyruo",
        supports_compaction=False,
        status_code=400,
    )
    # Even if a bogus entry for relay_compat/relay_strict were written, explicit profiles MUST remain untouched
    top_p_monitor.record_learned_compaction_provider(
        tmp_path,
        "relay_compat-2",
        supports_compaction=False,
        status_code=400,
    )

    learned = top_p_monitor.load_learned_compaction_providers(tmp_path)
    assert learned["keyruo"]["supports_compaction"] is False
    assert learned["keyruo"]["learned_from"] == "compact_http_400"

    # 2. Future session hitting `keyruo` (via local X-Gateway-Via or model name) immediately classifies as unsupported
    k_pol = relay_engine.resolve_compaction_policy(
        settings=settings,
        model_name="group/auto-gpt-6-3-astra",
        observed_provider="keyruo",
        learned_providers=learned,
    )
    assert k_pol["supports_compaction"] is False
    assert k_pol["skip_context_handoff"] is False
    assert k_pol["steer_context_tokens"] == 320000
    assert k_pol["hard_interrupt_context_tokens"] == 368000
    assert k_pol["reason"].startswith("auto_learned:keyruo")

    # 3. Direct `keyruo/gpt-6.3-astra` launch gets 999999 (auto-compact disabled)
    k_direct = relay_engine.resolve_compaction_policy(
        settings=settings,
        model_name="keyruo/gpt-6.3-astra",
        learned_providers=learned,
    )
    assert k_direct["auto_compact_token_limit"] == 999999

    # 4. Known explicit `relay_compat` & `relay_strict` profiles are NEVER overridden by auto-learned cache
    x_pol = relay_engine.resolve_compaction_policy(
        settings=settings,
        model_name="group/auto-gpt-6-3-astra",
        observed_provider="relay_compat-2",
        learned_providers=learned,
    )
    assert x_pol["supports_compaction"] is True
    assert x_pol["auto_compact_token_limit"] == 235000
    assert x_pol["reason"].startswith("profile:relay_compat")


def test_mixed_pool_no_top_p_auto_activates_shadow_monitor_and_ignores_gateway_placeholder_id() -> None:
    settings = _base_settings()

    # 1. Gateway's synthetic 29-char hex WS placeholder ID (`resp_1<23 hex>`) must NOT trigger T1 anomaly
    clean_placeholder = relay_engine.evaluate_provider_degradation(
        settings=settings,
        provider_name=None,
        model_name="auto/gpt-6.3-astra",
        top_p_signal={"observations": 0, "degraded": False},
        metadata_signals={"response_ids_seen": ["resp_18f640fd8583c16200000906"]},
        reasoning_depth={"samples": 15, "avg_reasoning_tokens": 190.0, "median_reasoning_tokens": 64.0, "zero_reasoning_ratio": 0.1},
    )
    assert clean_placeholder["detector"] == "shadow_no_top_p"
    assert clean_placeholder["shadow_mode"] is True
    assert clean_placeholder["enforce"] is False
    assert clean_placeholder["t1_response_id_anomaly"] is False
    assert clean_placeholder["suspected_degraded"] is False
    assert clean_placeholder["enforced_degraded"] is False

    # 2. Mixed-pool session with 0 top_p observations and shallow reasoning >= 12 turns -> shadow T2 hit, never enforced
    shadow_hit = relay_engine.evaluate_provider_degradation(
        settings=settings,
        provider_name=None,
        model_name="auto/gpt-6.3-astra",
        top_p_signal={"observations": 0, "degraded": False},
        metadata_signals={"response_ids_seen": ["resp_18f640fd8583c16200000906"]},
        reasoning_depth={"samples": 16, "avg_reasoning_tokens": 35.0, "median_reasoning_tokens": 15.0, "zero_reasoning_ratio": 0.5},
    )
    assert shadow_hit["detector"] == "shadow_no_top_p"
    assert shadow_hit["shadow_mode"] is True
    assert shadow_hit["t2_shallow_reasoning"] is True
    assert shadow_hit["suspected_degraded"] is True
    assert shadow_hit["enforced_degraded"] is False



