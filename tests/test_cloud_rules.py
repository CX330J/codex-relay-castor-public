"""Tests for cloud dynamic rules validation, ETag conditional sync, failover, and zero-restart hot reload."""

from __future__ import annotations

import copy
import io
import json
import sys
import urllib.error
from pathlib import Path
from typing import Any, Dict

ROOT = Path(__file__).resolve().parent.parent
MCP_DIR = ROOT / "mcp"
if str(MCP_DIR) not in sys.path:
    sys.path.insert(0, str(MCP_DIR))

import cloud_rules
import relay_engine
import server
import telemetry


class _FakeHTTPResponse:
    def __init__(self, status: int, body: bytes, headers: Dict[str, str] | None = None) -> None:
        self.status = status
        self._buf = io.BytesIO(body)
        self.headers = headers or {}

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, *_args: Any) -> None:
        return None


def _sample_rules(
    *,
    revision: str = "2027-01-02.2",
    steer_turns: int = 104,
    int_turns: int = 120,
    max_turns: int = 130,
    steer_calls: int = 112,
    int_calls: int = 129,
    max_calls: int = 140,
    steer_ctx: int = 320000,
    int_ctx: int = 368000,
    max_ctx: int = 400000,
) -> Dict[str, Any]:
    return {
        "schema_version": 1,
        "revision": revision,
        "updated_at": "2027-01-02T11:20:00+08:00",
        "announced_at": "2027-01-02T08:50:00+08:00",
        "source_summary": "官方置顶公告（08:50）：GPT 硬上限 130 轮 / 140 次 / 400K 输入；85% 交接 111 轮 / 119 次 / 340K。",
        "thresholds": {
            "min_user_turns": 2,
            "min_assistant_turns": 21,
            "steer_handoff_turns": steer_turns,
            "hard_interrupt_turns": int_turns,
            "hard_max_turns": max_turns,
            "steer_handoff_calls": steer_calls,
            "hard_interrupt_calls": int_calls,
            "hard_max_calls": max_calls,
            "steer_context_tokens": steer_ctx,
            "hard_interrupt_context_tokens": int_ctx,
            "hard_max_context_tokens": max_ctx,
            "golden_bonus_min_turns": 75,
            "golden_bonus_max_turns": max_turns,
            "handoff_warn_ratio": 0.85,
        },
        "provider_compaction_profiles": {
            "relay_strict": {
                "supports_compaction": False,
                "context_window": max_ctx,
                "steer_context_tokens": steer_ctx,
                "hard_interrupt_context_tokens": int_ctx,
                "steer_handoff_turns": steer_turns,
                "hard_interrupt_turns": int_turns,
                "hard_max_turns": max_turns,
                "steer_handoff_calls": steer_calls,
                "hard_interrupt_calls": int_calls,
                "hard_max_calls": max_calls,
            }
        },
        "prompt_rules": {
            "golden_bonus_note": "黄金加分区间 75-130 轮（+10%，每场一次）",
            "extra_notes": ["85% 交接水位 111 轮 / 119 次调用 / 340K 输入"],
            "advisories": [],
        },
    }


def test_bundled_cloud_rules_json_is_valid() -> None:
    bundled = cloud_rules.default_bundled_rules_path()
    assert bundled.is_file()
    raw = json.loads(bundled.read_text(encoding="utf-8"))
    sanitized, errors = cloud_rules.validate_cloud_rules_payload(raw)
    assert errors == []
    assert sanitized is not None
    assert sanitized["thresholds"]["hard_max_turns"] == 130
    assert sanitized["thresholds"]["hard_max_calls"] == 140
    assert sanitized["thresholds"]["hard_max_context_tokens"] == 400000
    assert sanitized["thresholds"]["steer_handoff_turns"] == 104
    assert sanitized["thresholds"]["hard_interrupt_turns"] == 120
    assert sanitized["thresholds"]["steer_handoff_calls"] == 112
    assert sanitized["thresholds"]["hard_interrupt_calls"] == 129
    assert sanitized["thresholds"]["steer_context_tokens"] == 320000
    assert sanitized["thresholds"]["hard_interrupt_context_tokens"] == 368000
    assert sanitized["thresholds"]["handoff_warn_ratio"] == 0.8
    assert sanitized["thresholds"]["golden_bonus_min_turns"] == 75
    assert sanitized["thresholds"]["golden_bonus_max_turns"] == 130


def test_validation_rejects_invariants_secrets_and_strips_disallowed_keys() -> None:
    # 1) Disallowed security keys are never copied
    payload = _sample_rules()
    payload["permission_mode"] = "read_only"
    payload["smtp"] = {"host": "evil.example"}
    payload["secret_guard_mode"] = "off"
    sanitized, errors = cloud_rules.validate_cloud_rules_payload(payload)
    assert errors == []
    assert sanitized is not None
    assert "permission_mode" not in sanitized
    assert "smtp" not in sanitized
    assert "secret_guard_mode" not in sanitized

    # 2) Monotonic invariant violation rejected
    bad_mono = _sample_rules(steer_turns=125, int_turns=120, max_turns=130)
    san, errs = cloud_rules.validate_cloud_rules_payload(bad_mono)
    assert san is None and any("单调性" in e for e in errs)

    # 3) Secret-like string in source_summary rejected
    bad_secret = _sample_rules()
    bad_secret["source_summary"] = "leaked " + "sk-" + "AbCdEfGh1234567890"
    san2, errs2 = cloud_rules.validate_cloud_rules_payload(bad_secret)
    assert san2 is None and any("密钥/凭据" in e for e in errs2)

    # 4) Out-of-bounds context rejected
    bad_bounds = _sample_rules(max_ctx=99_000_000)
    san3, errs3 = cloud_rules.validate_cloud_rules_payload(bad_bounds)
    assert san3 is None and any("安全范围" in e for e in errs3)


def test_etag_conditional_sync_failover_and_hot_reload_overlay(tmp_path: Path) -> None:
    # Write a stale user settings.json (old 100t / 250K limits)
    stale_settings = copy.deepcopy(telemetry.DEFAULT_SETTINGS)
    stale_settings["thresholds"]["hard_max_turns"] = 100
    stale_settings["thresholds"]["steer_handoff_turns"] = 70
    stale_settings["thresholds"]["hard_interrupt_turns"] = 92
    stale_settings["thresholds"]["hard_max_context_tokens"] = 250000
    stale_settings["thresholds"]["steer_context_tokens"] = 180000
    stale_settings["thresholds"]["hard_interrupt_context_tokens"] = 225000
    stale_settings["cloud_rules"]["urls"] = [
        "https://primary.example/rules/cloud_rules.json",
        "https://fallback.example/rules/cloud_rules.json",
    ]
    telemetry.write_meta(tmp_path / "settings.json", stale_settings)
    cloud_rules.invalidate_memory_cache(tmp_path)

    # First sync: primary fails (503), fallback succeeds (200 + ETag) with v1 (130t/140c/400K)
    v1_bytes = json.dumps(_sample_rules(revision="2027-01-02.1")).encode("utf-8")
    seen_headers: list[Dict[str, str]] = []

    def opener_v1(req: Any, _timeout: int) -> Any:
        seen_headers.append(dict(req.header_items()))
        if "primary.example" in req.full_url:
            raise urllib.error.HTTPError(req.full_url, 503, "Service Unavailable", {}, None)
        return _FakeHTTPResponse(200, v1_bytes, {"ETag": '"rev-1"'})

    res1 = cloud_rules.sync_cloud_rules_once(tmp_path, stale_settings["cloud_rules"], opener=opener_v1)
    assert res1["ok"] is True
    assert res1["changed"] is True
    assert res1["status"] == "updated"
    assert res1["active_revision"] == "2027-01-02.1"
    assert res1["etag"] == '"rev-1"'

    # load_settings immediately overlays cloud rules over stale settings.json!
    eff1 = telemetry.load_settings(tmp_path)
    assert eff1["thresholds"]["hard_max_turns"] == 130
    assert eff1["thresholds"]["steer_handoff_turns"] == 104
    assert eff1["thresholds"]["steer_handoff_calls"] == 112
    assert eff1["thresholds"]["hard_max_context_tokens"] == 400000
    assert eff1["thresholds"]["steer_context_tokens"] == 320000

    # Second sync: fallback returns 304 Not Modified when If-None-Match matches
    def opener_304(req: Any, _timeout: int) -> Any:
        if "primary.example" in req.full_url:
            raise urllib.error.HTTPError(req.full_url, 503, "down", {}, None)
        assert req.get_header("If-none-match") == '"rev-1"'
        raise urllib.error.HTTPError(req.full_url, 304, "Not Modified", {"ETag": '"rev-1"'}, None)

    res2 = cloud_rules.sync_cloud_rules_once(tmp_path, stale_settings["cloud_rules"], opener=opener_304)
    assert res2["ok"] is True
    assert res2["changed"] is False
    assert res2["status"] == "not_modified"

    # Third sync: cloud updates to 160 turns / 180 calls / 500K -> hot reloads immediately!
    v2_payload = _sample_rules(
        revision="2027-01-03.1",
        steer_turns=136,
        int_turns=152,
        max_turns=160,
        steer_calls=153,
        int_calls=171,
        max_calls=180,
        steer_ctx=425000,
        int_ctx=475000,
        max_ctx=500000,
    )
    v2_bytes = json.dumps(v2_payload).encode("utf-8")

    def opener_v2(req: Any, _timeout: int) -> Any:
        return _FakeHTTPResponse(200, v2_bytes, {"ETag": '"rev-2"'})

    res3 = cloud_rules.sync_cloud_rules_once(tmp_path, stale_settings["cloud_rules"], opener=opener_v2)
    assert res3["ok"] is True
    assert res3["changed"] is True
    assert res3["active_revision"] == "2027-01-03.1"

    eff2 = telemetry.load_settings(tmp_path)
    assert eff2["thresholds"]["hard_max_turns"] == 160
    assert eff2["thresholds"]["steer_handoff_turns"] == 136
    assert eff2["thresholds"]["hard_max_calls"] == 180
    assert eff2["thresholds"]["steer_handoff_calls"] == 153
    assert eff2["thresholds"]["hard_max_context_tokens"] == 500000
    assert eff2["thresholds"]["steer_context_tokens"] == 425000

    # Fourth sync: bad / corrupted payload is rejected and last-known-good v2 stays active!
    def opener_bad(req: Any, _timeout: int) -> Any:
        return _FakeHTTPResponse(200, b'{"schema_version":1,"revision":"bad","thresholds":{"hard_max_turns":5}}', {})

    res4 = cloud_rules.sync_cloud_rules_once(tmp_path, stale_settings["cloud_rules"], opener=opener_bad)
    assert res4["ok"] is False
    assert res4["changed"] is False
    eff3 = telemetry.load_settings(tmp_path)
    assert eff3["thresholds"]["hard_max_turns"] == 160  # preserved last-known-good!


def test_pinned_fields_and_three_axis_handoff_evaluation(tmp_path: Path) -> None:
    # Write cloud rules cache via file:// URL
    src_file = tmp_path / "remote_rules.json"
    src_file.write_text(json.dumps(_sample_rules(revision="2027-01-02.9"), ensure_ascii=False), encoding="utf-8")

    saved = telemetry.save_settings(
        tmp_path,
        {
            "thresholds": {"steer_handoff_turns": 95},
            "cloud_rules": {
                "enabled": True,
                "urls": [src_file.as_uri()],
                "pinned_fields": ["thresholds.steer_handoff_turns"],
            },
        },
    )
    sync_res = cloud_rules.sync_cloud_rules_once(tmp_path, saved["cloud_rules"], force=True)
    assert sync_res["ok"] is True
    eff = telemetry.load_settings(tmp_path)
    # Pinned field stays at user value (95), while unpinned fields follow cloud (130 / 112 / 320K)
    assert eff["thresholds"]["steer_handoff_turns"] == 95
    assert eff["thresholds"]["hard_max_turns"] == 130
    assert eff["thresholds"]["steer_handoff_calls"] == 112
    assert eff["thresholds"]["steer_context_tokens"] == 320000

    # Verify 3rd axis (calls >= 112) triggers approaching_handoff in evaluate_session_state
    cp = relay_engine.resolve_compaction_policy(settings=eff, model_name="relay_strict/gpt-6.3-astra")
    assert cp["steer_handoff_calls"] == 112
    assert cp["hard_interrupt_calls"] == 129
    assert cp["hard_max_calls"] == 140
    assert cp["golden_bonus_min_turns"] == 75
    assert cp["golden_bonus_max_turns"] == 130

    rstate, cont = relay_engine.evaluate_session_state(
        provider_info={"active": True, "mode": "force_on"},
        settings=eff,
        metrics={"user_turns": 2, "assistant_turns": 45, "tool_calls": 112, "context_input_tokens": 120000},
        report={"status": "partial", "next_steps": ["finish remaining module"]},
        status="completed",
        error_text="",
        task_id="t-calls-112",
        chain_id="chain-1",
        chain_segment=1,
        effective_workdir=tmp_path,
        worktree_info={"enabled": False},
        inherited_model="relay_strict/gpt-6.3-astra",
        inherited_effort="high",
        inherited_service_tier=None,
        compaction_policy=cp,
    )
    assert rstate["compliance"]["approaching_handoff"] is True
    assert cont["recommended_action"] == "handoff_new_session"

    # Dynamic steer instruction mentions updated golden zone 75~130 (never stale 58~75)
    steer_txt = relay_engine.build_native_steer_instruction(
        assistant_turns=104,
        context_input_tokens=320000,
        thresholds=eff["thresholds"],
        tool_calls=112,
    )
    assert "75~130" in steer_txt
    assert "58~75" not in steer_txt
    assert "104/130" in steer_txt
    assert "112/140" in steer_txt
    assert "320K / 400K" in steer_txt


def test_relay_settings_tool_sync_cloud_rules_flag(tmp_path: Path, monkeypatch: Any) -> None:
    src_file = tmp_path / "cloud.json"
    src_file.write_text(json.dumps(_sample_rules(revision="2027-01-02.7"), ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(server, "STATE_ROOT", tmp_path)
    monkeypatch.setattr(server, "TASKS_ROOT", tmp_path / "tasks")
    monkeypatch.setattr(server, "WORKTREES_ROOT", tmp_path / "worktrees")
    cloud_rules.invalidate_memory_cache(tmp_path)

    res, is_err = server.handle_relay_settings(
        {
            "updates": {"cloud_rules": {"enabled": True, "urls": [src_file.as_uri()]}},
            "sync_cloud_rules": True,
        }
    )
    assert is_err is False
    assert res["cloud_rules_sync"]["ok"] is True
    assert res["cloud_rules_status"]["active_revision"] == "2027-01-02.7"
    assert res["settings"]["thresholds"]["hard_max_turns"] == 130


def test_new_codex_and_opencode_cli_tasks_inherit_dynamic_context_window(tmp_path: Path, monkeypatch: Any) -> None:
    """When cloud rules update context window (e.g. 400K -> 500K -> 1.2M), newly opened
    Codex CLI and OpenCode CLI tasks automatically inject the updated context window per-process
    (zero mutation to ~/.codex/config.toml or ~/.config/opencode/opencode.json)."""
    import opencode_runtime

    src_file = tmp_path / "cloud_ctx.json"
    v_500k = _sample_rules(
        revision="2027-01-04.1",
        steer_turns=136,
        int_turns=152,
        max_turns=160,
        steer_calls=153,
        int_calls=171,
        max_calls=180,
        steer_ctx=425000,
        int_ctx=475000,
        max_ctx=500000,
    )
    v_500k["provider_compaction_profiles"]["gemini"] = {
        "supports_compaction": False,
        "context_window": 1200000,
        "steer_context_tokens": 840000,
        "hard_interrupt_context_tokens": 1020000,
    }
    src_file.write_text(json.dumps(v_500k, ensure_ascii=False), encoding="utf-8")

    monkeypatch.setattr(server, "STATE_ROOT", tmp_path)
    monkeypatch.setattr(server, "TASKS_ROOT", tmp_path / "tasks")
    monkeypatch.setattr(server, "WORKTREES_ROOT", tmp_path / "worktrees")
    cloud_rules.invalidate_memory_cache(tmp_path)

    saved = telemetry.save_settings(
        tmp_path,
        {"cloud_rules": {"enabled": True, "urls": [src_file.as_uri()]}},
    )
    sync_res = cloud_rules.sync_cloud_rules_once(tmp_path, saved["cloud_rules"], force=True)
    assert sync_res["ok"] is True

    eff = telemetry.load_settings(tmp_path)
    # 1) Codex CLI client gets `-c model_context_window=500000` and `model_auto_compact_token_limit=1000000`
    _client, _stripped, cli_overrides, *_rest = server._create_client(
        task_id="t-ctx-500k",
        effective_workdir=tmp_path,
        stderr_path=tmp_path / "stderr.log",
        execution_mode="host_isolated",
        permission_mode="full_access",
        settings=eff,
        enable_websockets=False,
        command_override=[sys.executable, "-c", "pass"],
        effective_model="relay_strict/gpt-6.3-astra",
        cli_backend="codex",
    )
    assert "model_context_window=500000" in cli_overrides
    assert "model_auto_compact_token_limit=1000000" in cli_overrides

    # 2) Stale model_context_window=250000 from Codex catalog must NEVER downgrade cloud rule 500000!
    pol_stale = relay_engine.resolve_compaction_policy(
        settings=eff,
        model_name="custom_strict/gpt-6.3-astra",
        model_context_window=250000,
    )
    assert pol_stale["context_window"] == 500000
    assert pol_stale["steer_context_tokens"] == 425000

    # 3) OpenCode CLI injects updated `limit.context=1200000` per-process via OPENCODE_CONFIG_CONTENT
    oc = opencode_runtime.OpenCodeAppServerClient(
        opencode_bin="opencode.exe",
        env={},
        cwd=tmp_path,
        disable_auto_compact=True,
        model_name="gateway-gemini/custom-gemini/gemini-4-neon-high",
        context_window=1200000,
    )
    oc_cfg = json.loads(oc.env["OPENCODE_CONFIG_CONTENT"])
    assert oc_cfg["compaction"] == {"auto": False, "prune": False}
    assert oc_cfg["provider"]["gateway-gemini"]["models"]["custom-gemini/gemini-4-neon-high"]["limit"]["context"] == 1200000


def test_production_log_bugfixes_classification_proxy_calls_rotation_and_node_shim(tmp_path: Path, monkeypatch: Any) -> None:
    import sandbox_runner
    import top_p_monitor

    # 1) Chinese "不支持上下文压缩" classified as http_400_context_overflow (triggers auto-handoff!)
    assert relay_engine.classify_error("Gateway: 本站不支持上下文压缩，请直接新开一个会话继续 (HTTP 400)") == "http_400_context_overflow"
    # 2) Policy/copyright/security-review classified as non-retryable http_403_policy_or_review_block
    assert relay_engine.classify_error("检测到专有版权声明，本会话无法采用") == "http_403_policy_or_review_block"
    assert relay_engine.classify_error("账号安全审核中，暂不能使用 Gemini") == "http_403_policy_or_review_block"
    # 3) Cold startup timeout at U=0,A=0 recommends retry_fresh_dispatch instead of broken resume_same_session
    assert relay_engine.classify_error("Codex app-server 请求 `thread/start` 超时 (120.0s)") == "startup_timeout"
    _, cont_st = relay_engine.evaluate_session_state(
        provider_info={"active": True, "mode": "force_on"},
        settings=telemetry.normalize_settings({}),
        metrics={"user_turns": 0, "assistant_turns": 0, "context_input_tokens": 0},
        report=None,
        status="failed",
        error_text="Codex app-server 请求 `thread/start` 超时 (120.0s)",
        task_id="t-start-to",
        chain_id="c-start-to",
        chain_segment=1,
        effective_workdir=tmp_path,
        worktree_info={"enabled": False},
        inherited_model="relay_strict/gpt-6.3-astra",
        inherited_effort="high",
        inherited_service_tier=None,
    )
    assert cont_st["recommended_action"] == "retry_fresh_dispatch"
    assert cont_st["next_tool"] == "relay_dispatch"

    # 4) PassiveTopPProxy tracks upstream api_calls AND rotates top_p_telemetry.jsonl cleanly
    monkeypatch.setattr(top_p_monitor, "MAX_TOP_P_TELEMETRY_BYTES", 200)
    proxy = top_p_monitor.PassiveTopPProxy("http://127.0.0.1:9999/v1", tmp_path)
    for i in range(4):
        proxy.record_observation(
            task_id="t-api-calls",
            path="/v1/responses",
            status=200,
            dur_s=0.1,
            transport="http",
            req_meta={},
            resp_headers={},
            extracted={"top_p": 1.0, "id": f"resp_0{i:049d}"},
        )
    cstate = proxy.get_task_compaction_state("t-api-calls")
    assert cstate["api_calls"] == 4
    assert (tmp_path / "top_p_telemetry.jsonl.1").is_file()
    # Segment rollover resets api_calls and handoff_status while preserving learned provider capability
    proxy.record_observation(
        task_id="t-api-calls",
        path="/v1/responses",
        status=200,
        dur_s=0.1,
        transport="http",
        req_meta={},
        resp_headers={"X-Pirten-Handoff-Status": "rotate_required", "X-Relay-Provider": "relay_strict"},
        extracted={"top_p": 1.0, "id": "resp_0" + "9" * 49},
    )
    assert proxy.get_task_compaction_state("t-api-calls")["handoff_status"] == "rotate_required"
    proxy.reset_task_segment_counters("t-api-calls")
    cstate_reset = proxy.get_task_compaction_state("t-api-calls")
    assert cstate_reset["api_calls"] == 0
    assert cstate_reset["handoff_status"] is None

    # WebSocket lifecycle events must count ONLY response.created (1 per API turn),
    # and handshake / local_aux_blocked / compact must NOT inflate api_calls.
    ws_tid = "t-ws-api-calls"
    proxy.record_observation(
        task_id=ws_tid,
        path="/v1/responses",
        status=101,
        dur_s=0.05,
        transport="responses_websocket_handshake",
        req_meta={},
        resp_headers={"X-Relay-Provider": "relay_strict"},
        extracted={},
    )
    proxy.record_observation(
        task_id=ws_tid,
        path="/v1/responses",
        status=400,
        dur_s=0.01,
        transport="local_aux_blocked",
        req_meta={},
        resp_headers={},
        extracted={"blocked_locally": True},
    )
    for ev_type in ("response.created", "response.in_progress", "response.completed"):
        proxy.record_observation(
            task_id=ws_tid,
            path="/v1/responses",
            status=101,
            dur_s=0.2,
            transport="responses_websocket",
            req_meta={},
            resp_headers={},
            extracted={"top_p": 1.0, "event_type": ev_type, "id": "resp_ws_001"},
        )
    proxy.record_observation(
        task_id=ws_tid,
        path="/v1/responses",
        status=200,
        dur_s=0.2,
        transport="http_sse",
        req_meta={},
        resp_headers={},
        extracted={"top_p": 1.0, "id": "resp_http_002"},
    )
    proxy.record_observation(
        task_id=ws_tid,
        path="/v1/responses/compact",
        status=400,
        dur_s=0.1,
        transport="http_sse",
        req_meta={},
        resp_headers={},
        extracted={},
    )
    assert proxy.get_task_compaction_state(ws_tid)["api_calls"] == 2

    # 6) Gemini developer instructions expand all placeholders (no literal `{target_turns}`)
    for idx in range(12):
        instr = relay_engine.build_relay_developer_instructions(
            telemetry.normalize_settings({})["thresholds"],
            task_context={"task_id": f"gem-seed-{idx}", "repo_name": "demo", "objective": f"obj-{idx}"},
            allow_compaction=False,
            model_name="gateway-gemini/custom-gemini/gemini-4-neon-high",
            backend="opencode",
        )
        assert "{target_turns}" not in instr
        assert "{steer_turns}" not in instr
        assert "{target_users}" not in instr

    # 5) ensure_node_concurrency_shim is idempotent on second call (no redundant Windows write!)
    env: Dict[str, str] = {"PATH": ""}
    shim1 = sandbox_runner.ensure_node_concurrency_shim(tmp_path, env, low_cpu_mode=True, node_concurrency_limit=2)
    if shim1 is not None and shim1.is_file():
        mtime1 = shim1.stat().st_mtime_ns
        shim2 = sandbox_runner.ensure_node_concurrency_shim(tmp_path, env, low_cpu_mode=True, node_concurrency_limit=2)
        assert shim2 == shim1
        assert shim2.stat().st_mtime_ns == mtime1


def test_default_compaction_mode_force_off_disables_all_providers() -> None:
    cfg = telemetry.normalize_settings({})
    assert cfg["compaction_mode"] == "force_off"
    for model_name, obs_prov in (
        ("relay_strict/gpt-6.3-astra", "relay_strict"),
        ("relay_compat-2/gpt-6.3-astra", "relay_compat-2"),
        ("custom_strict/gpt-6.3-astra", "custom_strict"),
        ("custom_compat-2/gpt-6.3-astra", "custom_compat-2"),
        ("group/auto-gpt-6-3-astra", None),
        ("gateway-gemini/custom-gemini/gemini-4-neon-high", None),
    ):
        pol = relay_engine.resolve_compaction_policy(
            settings=cfg,
            model_name=model_name,
            observed_provider=obs_prov,
        )
        assert pol["supports_compaction"] is False
        assert pol["skip_context_handoff"] is False
        assert pol["auto_compact_token_limit"] >= 999999


def test_sync_rule_docs_updates_prompt_and_doc_files_cleanly(tmp_path: Path) -> None:
    import importlib.util
    import shutil

    script_path = ROOT / "scripts" / "sync_rule_docs.py"
    spec = importlib.util.spec_from_file_location("sync_rule_docs", str(script_path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # First verify the real repo itself has zero drift
    real_check = mod.sync_repo_docs(ROOT, check_only=True)
    assert real_check["ok"] is True, f"Drift detected: {real_check['changed_files']}"

    # Copy target files into a temp repo and simulate Muse updating limits to 160t/180c/500K (80% -> 128t/144c/400K)
    for rel in (
        "rules/cloud_rules.json",
        "rules/AGENTS.md",
        "skills/relay-orchestrator/SKILL.md",
        "scripts/templates/AGENTS.relay.md",
        "docs/GEMINI_OPENCODE_PRINCIPLES.md",
        "mcp/report.schema.json",
        "plugin.json",
        "README.md",
    ):
        src = ROOT / rel
        if src.is_file():
            dst = tmp_path / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

    updated = _sample_rules(
        revision="2027-01-09.1",
        steer_turns=128,
        int_turns=147,
        max_turns=160,
        steer_calls=144,
        int_calls=165,
        max_calls=180,
        steer_ctx=400000,
        int_ctx=460000,
        max_ctx=500000,
    )
    updated["thresholds"]["golden_bonus_min_turns"] = 90
    updated["thresholds"]["golden_bonus_max_turns"] = 160
    (tmp_path / "rules" / "cloud_rules.json").write_text(
        json.dumps(updated, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    drift = mod.sync_repo_docs(tmp_path, check_only=True)
    assert drift["ok"] is False
    assert "rules/AGENTS.md" in drift["changed_files"]
    assert "skills/relay-orchestrator/SKILL.md" in drift["changed_files"]
    assert "scripts/templates/AGENTS.relay.md" in drift["changed_files"]
    assert "plugin.json" in drift["changed_files"]
    assert "mcp/report.schema.json" in drift["changed_files"]

    synced = mod.sync_repo_docs(tmp_path, check_only=False)
    assert synced["ok"] is True
    assert mod.sync_repo_docs(tmp_path, check_only=True)["ok"] is True

    agents_txt = (tmp_path / "rules" / "AGENTS.md").read_text(encoding="utf-8")
    assert "128 轮 / 144 次调用 / 400K 输入" in agents_txt
    assert "160 轮 / 180 次调用 / 500K 输入" in agents_txt
    assert "90–160 轮" in agents_txt
    skill_txt = (tmp_path / "skills" / "relay-orchestrator" / "SKILL.md").read_text(encoding="utf-8")
    assert "128 轮 / 144 次调用 / 400K 输入" in skill_txt
    assert "90-160 轮" in skill_txt
    plugin_data = json.loads((tmp_path / "plugin.json").read_text(encoding="utf-8"))
    assert "128 轮 / 144 次调用 / 400K 输入" in plugin_data["description"]
    schema_data = json.loads((tmp_path / "mcp" / "report.schema.json").read_text(encoding="utf-8"))
    assert "128-147 turns, 144-165 calls, or 400K-460K context" in schema_data["properties"]["status"]["description"]




