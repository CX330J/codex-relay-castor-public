"""Unit tests for Relay keyword detection, rollout parsing, and state machine."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "mcp"))

from relay_engine import (
    build_min_turn_followup_prompt,
    classify_error,
    detect_target_provider,
    evaluate_session_state,
    is_websocket_transport_error,
    parse_rollout_file,
    resolve_websocket_overrides,
)
from telemetry import normalize_settings


class TestRelayEngine(unittest.TestCase):
    def test_custom_keyword_detection_is_readonly_and_accurate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            codex_home = base / "codex_home"
            codex_home.mkdir()
            cfg = codex_home / "config.toml"
            original_toml = (
                'model_provider = "relay"\n'
                'model = "gpt-6.3-astra"\n'
                '[model_providers.relay]\n'
                'name = "Relay Gateway"\n'
                'base_url = "https://api.relay.example/v1"\n'
            )
            cfg.write_text(original_toml, encoding="utf-8")
            settings_default = normalize_settings({})
            # Default mode is now force_on: enabling the plugin enforces turn rules unconditionally
            res_default = detect_target_provider(workdir=base, settings=settings_default, codex_home=codex_home, env={})
            self.assertTrue(res_default["active"])
            self.assertEqual(res_default["mode"], "force_on")
            self.assertEqual(cfg.read_text(encoding="utf-8"), original_toml)

            # In explicit 'auto' mode, matches strictly on request URL/endpoint/provider config
            settings = normalize_settings({"optimization_mode": "auto"})
            res = detect_target_provider(workdir=base, settings=settings, codex_home=codex_home, env={})
            self.assertTrue(res["active"])
            self.assertEqual(res["matched_keyword"], "relay")
            # Host config.toml MUST remain byte-for-byte untouched
            self.assertEqual(cfg.read_text(encoding="utf-8"), original_toml)

            # Non-matching URL stays passthrough EVEN if model string contains "relay"
            cfg2 = codex_home / "config.toml"
            cfg2.write_text(
                'model_provider = "ollama"\nmodel = "relay/gpt-6.3-astra"\n[model_providers.ollama]\nname = "Local"\nbase_url = "http://localhost:11434/v1"\n',
                encoding="utf-8",
            )
            res2 = detect_target_provider(
                workdir=base,
                settings=settings,
                call_args={"model": "relay/gpt-6.3-astra"},
                codex_home=codex_home,
                env={},
            )
            self.assertFalse(res2["active"])

            # Adding request URL host/port or provider keyword activates immediately
            custom_settings = normalize_settings({"optimization_mode": "auto", "provider_keywords": ["relay", "proxy", "localhost:11434"]})
            res3 = detect_target_provider(workdir=base, settings=custom_settings, codex_home=codex_home, env={})
            self.assertTrue(res3["active"])
            self.assertEqual(res3["matched_keyword"], "localhost:11434")
            self.assertIn("base_url", res3["matched_source"])

    def test_parse_rollout_file_counts_turns_and_last_context(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rf = Path(td) / "rollout-demo.jsonl"
            events = [
                {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "# AGENTS.md instructions\n<INSTRUCTIONS>demo</INSTRUCTIONS>"}]}},
                {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "实现功能 A"}]}},
                {"type": "response_item", "payload": {"type": "function_call"}},
                {"type": "response_item", "payload": {"type": "function_call_output"}},
                {"type": "token_usage_record", "payload": {}},
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "last_token_usage": {"input_tokens": 185000, "cached_input_tokens": 160000},
                            "total_token_usage": {"input_tokens": 900000, "cached_input_tokens": 810000},
                            "model_context_window": 250000,
                        },
                    },
                },
                {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "补充测试并验收"}]}},
                {"type": "token_usage_record", "payload": {}},
            ]
            rf.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
            metrics = parse_rollout_file(rf)
            self.assertEqual(metrics["user_turns"], 2)
            self.assertEqual(metrics["assistant_turns"], 2)
            self.assertEqual(metrics["context_input_tokens"], 185000)
            self.assertEqual(metrics["cache_hit_ratio"], 0.9)
            self.assertEqual(metrics["missing_tool_outputs"], 0)

    def test_parse_rollout_file_ignores_mid_turn_steer_for_user_turns(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rf = Path(td) / "rollout-seg2.jsonl"
            events = [
                {"type": "event_msg", "payload": {"type": "task_started"}},
                {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "# AGENTS.md instructions\n<INSTRUCTIONS>demo</INSTRUCTIONS>"}]}},
                {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "请先阅读 HANDOFF.md 继续任务"}]}},
                {"type": "token_usage_record", "payload": {}},
                # Mid-turn steer injects a role=user item without a new task_started
                {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "用户要求立刻收尾"}]}},
                {"type": "token_usage_record", "payload": {}},
                {"type": "event_msg", "payload": {"type": "task_complete"}},
            ]
            rf.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
            metrics = parse_rollout_file(rf)
            self.assertEqual(metrics["user_turns"], 1)
            self.assertEqual(metrics["steer_messages"], 1)
            self.assertEqual(metrics["assistant_turns"], 2)

    def test_followup_prompt_uses_concise_turn2_when_assistant_turns_already_met(self) -> None:
        prompt = build_min_turn_followup_prompt(
            user_turns=1,
            assistant_turns=40,
            min_user_turns=2,
            min_assistant_turns=21,
            followup_index=1,
            files_changed=["index.html"],
            tests_summary="Playwright 回归通过",
        )
        self.assertIn("index.html", prompt)
        self.assertIn("Playwright 回归通过", prompt)
        self.assertIn("针对性测试", prompt)
        self.assertNotIn("补齐本段第", prompt)
        self.assertNotIn("还需至少", prompt)

    def test_recommended_builtin_prompts_adapt_per_task_and_avoid_static_templates(self) -> None:
        from relay_engine import (
            build_golden_turn2_handoff_prompt,
            build_handoff_opening_prompt,
            build_relay_developer_instructions,
            extract_task_prompt_context,
        )

        err2 = (
            "Gateway: 请求已拦截，未转发。请检查对话和工具输出中疑似API Key 或访问令牌的内容，"
            "移除或脱敏后重试，或新开会话。 (HTTP 400, invalid_request_error)"
        )
        self.assertEqual(classify_error(err2), "http_400_credential_block")

        settings = normalize_settings({})
        with tempfile.TemporaryDirectory() as td1, tempfile.TemporaryDirectory() as td2:
            p1 = Path(td1) / "order-service"
            p2 = Path(td2) / "harmony-gallery"
            p1.mkdir()
            p2.mkdir()
            (p1 / "pyproject.toml").write_text("[project]\nname='order-service'\n", encoding="utf-8")
            (p2 / "oh-package.json5").write_text("{}\n", encoding="utf-8")

            ctx_bug = extract_task_prompt_context(
                task_id="task-order-lock-01",
                workdir=p1,
                spec_text="修复 src/orders/inventory.py 并发扣库存死锁报错并补充 pytest 并发用例",
                title="修复订单并发扣库存死锁",
                chain_segment=1,
            )
            ctx_ui = extract_task_prompt_context(
                task_id="task-gallery-ui-02",
                workdir=p2,
                spec_text="重构 entry/src/main/ets/pages/AlbumGrid.ets 页面布局与组件状态联动",
                title="重构相册网格页面布局",
                chain_segment=1,
            )
            dev_bug = build_relay_developer_instructions(settings["thresholds"], task_context=ctx_bug)
            dev_ui = build_relay_developer_instructions(settings["thresholds"], task_context=ctx_ui)

            # Distinct task-adapted prompts (no identical static template across tasks)
            self.assertNotEqual(dev_bug, dev_ui)
            self.assertNotEqual(dev_bug.splitlines()[0], dev_ui.splitlines()[0])
            self.assertIn("order-service", dev_bug)
            self.assertIn("pytest", dev_bug)
            self.assertIn("src/orders/inventory.py", dev_bug)
            self.assertIn("harmony-gallery", dev_ui)
            self.assertIn("hvigorw", dev_ui)
            self.assertIn("entry/src/main/ets/pages/AlbumGrid.ets", dev_ui)
            for dev in (dev_bug, dev_ui):
                self.assertIn("HANDOFF.md", dev)
                self.assertNotIn("Authorization", dev)
                self.assertNotIn("access_token", dev)

        golden = build_golden_turn2_handoff_prompt(
            82,
            160000,
            will_handoff=True,
            files_changed=["src/orders/inventory.py"],
            objective="修复订单并发扣库存死锁",
            task_id="task-order-lock-01",
        )
        self.assertNotIn("第 2 轮用户交互", golden)
        self.assertIn("针对性测试", golden)
        self.assertIn("src/orders/inventory.py", golden)

        open_a = build_handoff_opening_prompt(
            "HANDOFF.md",
            chain_segment=2,
            objective="修复订单并发扣库存锁竞争",
            next_steps=["补充并发下单集成测试并复跑 pytest"],
            task_id="task-order-lock-01",
            test_hint="pytest 定向用例",
        )
        open_b = build_handoff_opening_prompt(
            "HANDOFF.md",
            chain_segment=2,
            objective="重构支付回调验签模块",
            next_steps=["校验签名失败分支并运行单元测试"],
            task_id="task-pay-verify-02",
            test_hint="go test 定向包测试",
        )
        self.assertNotEqual(open_a, open_b)
        self.assertIn("修复订单并发扣库存锁竞争", open_a)
        self.assertIn("pytest 定向用例", open_a)
        self.assertIn("go test 定向包测试", open_b)

    def test_error_classification(self) -> None:
        self.assertEqual(classify_error("HTTP 400 context_length_exceeded 250K"), "http_400_context_overflow")
        self.assertEqual(
            classify_error("custom-gemini: 本站仅支持带工具调用的编程 Agent 客户端，不支持纯聊天/无工具调用，本次不扣额度 (HTTP 400)"),
            "http_400_context_overflow",
        )
        self.assertEqual(classify_error("HTTP 429 rate limit exceeded"), "http_429_quota")
        self.assertEqual(classify_error("model codex-auto-review not available"), "auto_review_unsupported")
        self.assertEqual(classify_error("session reached 100 calls limit"), "max_turns_100")
        self.assertEqual(classify_error("session reached 80 turns limit"), "max_turns_100")
        self.assertEqual(classify_error("session reached 95 calls limit"), "max_turns_100")

    def test_websocket_preflight_skips_unsupported_provider_silently(self) -> None:
        # Provider explicitly sets supports_websockets = false -> skip silently with no error
        overrides1, eff1, reason1 = resolve_websocket_overrides(
            True,
            {"provider_name": "sub2api", "provider_supports_websockets": False, "provider_wire_api": "responses"},
        )
        self.assertEqual(overrides1, [])
        self.assertFalse(eff1)
        self.assertEqual(reason1, "provider_disabled_in_config")

        # Provider uses wire_api = "chat" -> skip silently
        overrides2, eff2, reason2 = resolve_websocket_overrides(
            True,
            {"provider_name": "legacy_chat", "provider_supports_websockets": None, "provider_wire_api": "chat"},
        )
        self.assertEqual(overrides2, [])
        self.assertFalse(eff2)
        self.assertEqual(reason2, "unsupported_wire_api:chat")

        # Provider uses responses and did not disable WS -> inject temporary process overrides
        overrides3, eff3, reason3 = resolve_websocket_overrides(
            True,
            {"provider_name": "gateway", "provider_supports_websockets": None, "provider_wire_api": "responses"},
        )
        self.assertTrue(eff3)
        self.assertIsNone(reason3)
        self.assertIn("features.responses_websockets_v2=true", overrides3)
        self.assertIn("model_providers.gateway.supports_websockets=true", overrides3)

        self.assertTrue(is_websocket_transport_error("WebSocket handshake failed: HTTP 426 Upgrade Required"))
        self.assertTrue(is_websocket_transport_error("failed to connect to wss://api.example/v1/responses"))
        self.assertFalse(is_websocket_transport_error("SyntaxError: invalid token in user code"))

    def test_state_machine_enforces_min_floor_and_rollover(self) -> None:
        err2 = (
            "Gateway: 请求已拦截，未转发。请检查对话和工具输出中疑似API Key 或访问令牌的内容，"
            "移除或脱敏后重试，或新开会话。 (HTTP 400, invalid_request_error)"
        )
        self.assertEqual(classify_error(err2), "http_400_credential_block")

        settings = normalize_settings({})
        p_info = {"active": True, "mode": "auto", "matched_keyword": "relay", "matched_source": "config"}

        # Below min turns -> must resume_same_session
        ps1, cont1 = evaluate_session_state(
            provider_info=p_info,
            settings=settings,
            metrics={"user_turns": 1, "assistant_turns": 15, "context_input_tokens": 60000},
            report={"status": "completed", "open_issues": []},
            status="completed",
            error_text="",
            task_id="t1",
            chain_id="c1",
            chain_segment=1,
            effective_workdir=Path("."),
            worktree_info={"enabled": True},
            inherited_model="gpt-6.3-astra",
            inherited_effort="high",
            inherited_service_tier="default",
        )
        self.assertFalse(ps1["compliance"]["meets_min_user_turns"])
        self.assertFalse(ps1["compliance"]["meets_min_assistant_turns"])
        self.assertEqual(cont1["recommended_action"], "resume_same_session")

        # Hit 72 turns -> resume_blocked & handoff_new_session
        ps2, cont2 = evaluate_session_state(
            provider_info=p_info,
            settings=settings,
            metrics={"user_turns": 2, "assistant_turns": 73, "context_input_tokens": 195000},
            report={"status": "partial", "open_issues": ["more tests"]},
            status="completed",
            error_text="",
            task_id="t2",
            chain_id="c2",
            chain_segment=1,
            effective_workdir=Path("."),
            worktree_info={"enabled": True},
            inherited_model="gpt-6.3-astra",
            inherited_effort="high",
            inherited_service_tier="fast",
        )
        self.assertTrue(ps2["compliance"]["resume_blocked"])
        self.assertEqual(cont2["recommended_action"], "handoff_new_session")
        self.assertEqual(cont2["next_tool"], "relay_dispatch")
        self.assertEqual(cont2["next_call_params"]["reuse_worktree_from"], "t2")

        # Cleanly completed at 56 turns with informational open_issues and empty next_steps -> ready_for_accept (no wasteful handoff)
        ps3, cont3 = evaluate_session_state(
            provider_info=p_info,
            settings=settings,
            metrics={"user_turns": 2, "assistant_turns": 56, "context_input_tokens": 144000},
            report={"status": "completed", "open_issues": ["实体手机未连接"], "next_steps": []},
            status="completed",
            error_text="",
            task_id="t3",
            chain_id="c3",
            chain_segment=1,
            effective_workdir=Path("."),
            worktree_info={"enabled": True},
            inherited_model="gpt-6.3-astra",
            inherited_effort="xhigh",
            inherited_service_tier="fast",
        )
        self.assertTrue(ps3["compliance"]["resume_blocked"])
        self.assertEqual(cont3["recommended_action"], "ready_for_accept")

    def test_credential_block_locks_resume_and_avoids_trigger_words(self) -> None:
        from relay_engine import build_relay_developer_instructions, classify_error

        err = (
            '{"error":{"code":"invalid_request_error","message":"Gateway: '
            '检测到请求包含疑似真实密钥/私钥/凭据，已拦截未转发，请移除或脱敏后重试或新开会话 '
            '(HTTP 400, invalid_request_error)"}}'
        )
        self.assertEqual(classify_error(err), "http_400_credential_block")

        err2 = (
            "Gateway: 请求已拦截，未转发。请检查对话和工具输出中疑似API Key 或访问令牌的内容，"
            "移除或脱敏后重试，或新开会话。 (HTTP 400, invalid_request_error)"
        )
        self.assertEqual(classify_error(err2), "http_400_credential_block")

        settings = normalize_settings({})
        p_info = {"active": True, "mode": "force_on", "matched_keyword": "relay", "matched_source": "test"}
        ps, cont = evaluate_session_state(
            provider_info=p_info,
            settings=settings,
            metrics={"user_turns": 1, "assistant_turns": 35, "context_input_tokens": 70000},
            report={"status": "failed"},
            status="failed",
            error_text=err,
            task_id="t-cred",
            chain_id="c-cred",
            chain_segment=1,
            effective_workdir=Path("."),
            worktree_info={"enabled": True},
            inherited_model="auto/gpt-6.3-astra",
            inherited_effort="xhigh",
            inherited_service_tier="default",
        )
        self.assertEqual(ps["error_class"], "http_400_credential_block")
        self.assertTrue(ps["compliance"]["resume_blocked"])
        self.assertEqual(cont["recommended_action"], "handoff_new_session")
        self.assertEqual(cont["next_tool"], "relay_dispatch")

        dev_instructions = build_relay_developer_instructions(settings["thresholds"])
        self.assertNotIn("Authorization", dev_instructions)
        self.assertNotIn("access_token", dev_instructions)

    def test_gemini_only_context_budget_and_20_turn_pacing_prompts(self) -> None:
        from relay_engine import (
            build_handoff_opening_prompt,
            build_min_turn_followup_prompt,
            build_relay_developer_instructions,
            extract_task_prompt_context,
            is_gemini_model,
        )

        # Model detection: Gemini/Neon/OpenCode-default only; non-Gemini models unaffected
        self.assertTrue(is_gemini_model("gateway-gemini/custom-gemini/gemini-4-neon-high", "opencode"))
        self.assertTrue(is_gemini_model("custom-gemini/gemini-4-neon", None))
        self.assertTrue(is_gemini_model("google/gemini-3.5-pro", "opencode"))
        self.assertTrue(is_gemini_model(None, "opencode"))
        self.assertFalse(is_gemini_model("auto/gpt-6.3-astra", "codex"))
        self.assertFalse(is_gemini_model("auto/gpt-6.3-astra", "opencode"))
        self.assertFalse(is_gemini_model(None, "codex"))
        self.assertFalse(is_gemini_model(None, None))

        settings = normalize_settings({})
        with tempfile.TemporaryDirectory() as td1, tempfile.TemporaryDirectory() as td2:
            p1 = Path(td1) / "py-billing"
            p2 = Path(td2) / "harmony-player"
            p1.mkdir()
            p2.mkdir()
            (p1 / "pyproject.toml").write_text("[project]\nname='py-billing'\n", encoding="utf-8")
            (p2 / "oh-package.json5").write_text("{}\n", encoding="utf-8")

            ctx_py = extract_task_prompt_context(
                task_id="task-gem-py-01",
                workdir=p1,
                spec_text="修复 src/billing/invoice.py 折扣计算精度问题并补充 pytest 用例",
                title="修复账单折扣计算精度",
                chain_segment=1,
            )
            ctx_hm = extract_task_prompt_context(
                task_id="task-gem-hm-02",
                workdir=p2,
                spec_text="优化 entry/src/main/ets/pages/PlayerPage.ets 进度条拖拽卡顿",
                title="优化播放器进度条交互",
                chain_segment=1,
            )

            gem_py = build_relay_developer_instructions(
                settings["thresholds"],
                task_context=ctx_py,
                allow_compaction=False,
                model_name="gateway-gemini/custom-gemini/gemini-4-neon-high",
                backend="opencode",
            )
            gem_hm = build_relay_developer_instructions(
                settings["thresholds"],
                task_context=ctx_hm,
                allow_compaction=False,
                model_name="gateway-gemini/custom-gemini/gemini-4-neon-high",
                backend="opencode",
            )
            gpt_py = build_relay_developer_instructions(
                settings["thresholds"],
                task_context=ctx_py,
                allow_compaction=False,
                model_name="auto/gpt-6.3-astra",
                backend="codex",
            )
            default_py = build_relay_developer_instructions(
                settings["thresholds"],
                task_context=ctx_py,
                allow_compaction=False,
            )

            # Non-Gemini output stays completely unchanged
            self.assertEqual(gpt_py, default_py)
            self.assertNotIn("100~200", gpt_py)
            self.assertNotIn("定位一小块", gpt_py)

            # Gemini gets project-adaptive 250K context control + ~20-turn & 2-user-turn pacing
            self.assertNotEqual(gem_py, gem_hm)
            self.assertIn("-q --tb=short", gem_py)
            self.assertIn("pytest", gem_py)
            self.assertIn("hvigorw", gem_hm)
            for dev in (gem_py, gem_hm):
                self.assertIn("100~200", dev)
                self.assertIn("定位一小块", dev)
                self.assertIn("250K", dev)
                self.assertIn("75%", dev)
                self.assertIn("21", dev)
                self.assertIn("2 轮用户交互", dev)
                self.assertIn("/compact", dev)
                self.assertIn("HANDOFF.md", dev)
                for forbidden in ("降档", "降智", "top_p", "Authorization", "access_token"):
                    self.assertNotIn(forbidden, dev)

        # Follow-up & handoff opening prompts also add concise Gemini-only reminder
        fu_gem = build_min_turn_followup_prompt(
            user_turns=1,
            assistant_turns=10,
            min_user_turns=2,
            min_assistant_turns=21,
            followup_index=1,
            files_changed=["src/billing/invoice.py"],
            tests_summary="pytest passed",
            task_id="task-gem-py-01",
            model_name="gateway-gemini/custom-gemini/gemini-4-neon-high",
            backend="opencode",
        )
        fu_gpt = build_min_turn_followup_prompt(
            user_turns=1,
            assistant_turns=10,
            min_user_turns=2,
            min_assistant_turns=21,
            followup_index=1,
            files_changed=["src/billing/invoice.py"],
            tests_summary="pytest passed",
            task_id="task-gem-py-01",
            model_name="auto/gpt-6.3-astra",
            backend="codex",
        )
        self.assertIn("100~200", fu_gem)
        self.assertNotIn("100~200", fu_gpt)

        ho_gem = build_handoff_opening_prompt(
            "HANDOFF.md",
            chain_segment=2,
            objective="修复账单折扣计算精度",
            task_id="task-gem-py-01",
            model_name="gateway-gemini/custom-gemini/gemini-4-neon-high",
            backend="opencode",
        )
        ho_gpt = build_handoff_opening_prompt(
            "HANDOFF.md",
            chain_segment=2,
            objective="修复账单折扣计算精度",
            task_id="task-gem-py-01",
            model_name="auto/gpt-6.3-astra",
            backend="codex",
        )
        self.assertIn("100~200", ho_gem)
        self.assertIn("定位一小块", ho_gem)
        self.assertNotIn("100~200", ho_gpt)


if __name__ == "__main__":
    unittest.main()
