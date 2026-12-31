"""Tests for Guardian (gpt-5.6-luna) fallback, moderationMetadata stall watchdog, and stalled status detection."""

from __future__ import annotations

import datetime
import importlib
import json
import os
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
MCP_DIR = TESTS_DIR.parent / "mcp"
sys.path.insert(0, str(MCP_DIR))

import relay_engine
import sandbox_runner
import telemetry


class GuardianStallFixTests(unittest.TestCase):
    def test_guardian_error_detection_and_classification(self) -> None:
        self.assertTrue(sandbox_runner.is_guardian_review_error("HTTP 400: model gpt-5.6-luna not found"))
        self.assertTrue(sandbox_runner.is_guardian_review_error("stuck after turn/moderationMetadata"))
        self.assertTrue(sandbox_runner.is_guardian_review_error("guardian_moderation_stall"))
        self.assertTrue(sandbox_runner.is_guardian_review_error("Guardian security review unsupported (400)"))
        # Ordinary prose mentioning guardian must not false-positive
        self.assertFalse(sandbox_runner.is_guardian_review_error("Refactored the guardian helper class name"))
        self.assertFalse(sandbox_runner.is_guardian_review_error("All unit tests passed"))

        self.assertEqual(
            relay_engine.classify_error("HTTP 400: model gpt-5.6-luna not supported"),
            "auto_review_unsupported",
        )
        self.assertEqual(
            relay_engine.classify_error("turn/moderationMetadata timeout"),
            "auto_review_unsupported",
        )

    def test_inspect_task_liveness_and_monitor_flag_stalled_tasks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            t_stalled = state_dir / "tasks" / "t-stalled"
            t_fresh = state_dir / "tasks" / "t-fresh"
            t_stalled.mkdir(parents=True)
            t_fresh.mkdir(parents=True)

            old_ts = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=1500)).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
            now_ts = telemetry.utc_now()

            meta_stalled = {
                "task_id": "t-stalled",
                "title": "Stalled task",
                "status": "running",
                "pid": 12345,
                "round": 1,
                "last_event_at": old_ts,
                "last_event_method": "turn/moderationMetadata",
                "updated_at": old_ts,
                "relay_state": {"active": True, "metrics": {"user_turns": 1, "assistant_turns": 10, "context_input_tokens": 50000}},
            }
            meta_fresh = {
                "task_id": "t-fresh",
                "title": "Fresh task",
                "status": "running",
                "pid": 12346,
                "round": 1,
                "last_event_at": now_ts,
                "last_event_method": "item/completed",
                "updated_at": now_ts,
                "relay_state": {"active": True, "metrics": {"user_turns": 1, "assistant_turns": 10, "context_input_tokens": 50000}},
            }
            telemetry.write_meta(t_stalled / "meta.json", meta_stalled)
            telemetry.write_meta(t_fresh / "meta.json", meta_fresh)

            prev_env = os.environ.get("RELAY_CASTOR_STATE_DIR")
            os.environ["RELAY_CASTOR_STATE_DIR"] = str(state_dir)
            try:
                import server

                importlib.reload(server)
                with mock.patch.object(server, "pid_alive", return_value=True):
                    st_one, is_err = server.handle_relay_status({"task_id": "t-stalled"})
                    self.assertFalse(is_err)
                    self.assertTrue(st_one["process_alive"])
                    self.assertTrue(st_one["stalled"])
                    self.assertFalse(st_one["alive"])
                    self.assertEqual(st_one["last_event_method"], "turn/moderationMetadata")
                    self.assertGreaterEqual(st_one["idle_seconds"], 1400)

                    payload, text = server.handle_relay_monitor({"limit": 10})
                    self.assertEqual(payload["active_count"], 1)
                    self.assertEqual(payload["stalled_count"], 1)
                    self.assertIn("[stalled] t-stalled", text)
                    self.assertIn("[running] t-fresh", text)
                    self.assertIn("卡死 1", text)
            finally:
                if prev_env is None:
                    os.environ.pop("RELAY_CASTOR_STATE_DIR", None)
                else:
                    os.environ["RELAY_CASTOR_STATE_DIR"] = prev_env

    def test_tool_schema_defaults_permission_mode_to_full_access(self) -> None:
        import server

        tools = {t["name"]: t for t in server.TOOL_DEFINITIONS}
        disp_pm = tools["relay_dispatch"]["inputSchema"]["properties"]["permission_mode"]
        self.assertEqual(disp_pm["default"], "full_access")
        self.assertEqual(disp_pm["enum"][0], "full_access")
        res_pm = tools["relay_resume"]["inputSchema"]["properties"]["permission_mode"]
        self.assertEqual(res_pm["enum"][0], "full_access")

    def test_workspace_write_moderation_stall_auto_recovers_to_full_access(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            workdir = root / "proj"
            workdir.mkdir()
            mock_script = root / "mock_guardian_stall.py"
            mock_script.write_text(
                textwrap.dedent(
                    """\
                    import json, sys, time

                    thread_id = "thr-guardian-1"
                    turn_seq = 0
                    for raw in sys.stdin:
                        line = raw.strip()
                        if not line:
                            continue
                        msg = json.loads(line)
                        mid = msg.get("id")
                        method = msg.get("method")
                        params = msg.get("params") or {}
                        if method == "initialize":
                            sys.stdout.write(json.dumps({"id": mid, "result": {"serverInfo": {"name": "mock"}}}) + "\\n")
                            sys.stdout.flush()
                        elif method == "config/read":
                            sys.stdout.write(json.dumps({"id": mid, "result": {"config": {}}}) + "\\n")
                            sys.stdout.flush()
                        elif method == "thread/start":
                            sys.stdout.write(json.dumps({"id": mid, "result": {"thread": {"id": thread_id}}}) + "\\n")
                            sys.stdout.flush()
                        elif method == "thread/resume":
                            sys.stdout.write(json.dumps({"id": mid, "result": {"thread": {"id": params.get("threadId", thread_id)}}}) + "\\n")
                            sys.stdout.flush()
                        elif method == "turn/start":
                            turn_seq += 1
                            tid = f"turn-{turn_seq}"
                            sb_type = ((params.get("sandboxPolicy") or {}).get("type")) or ""
                            sys.stdout.write(json.dumps({"id": mid, "result": {"turn": {"id": tid}}}) + "\\n")
                            sys.stdout.write(json.dumps({"method": "turn/started", "params": {"threadId": thread_id, "turn": {"id": tid}}}) + "\\n")
                            sys.stdout.flush()
                            if sb_type == "workspaceWrite":
                                # Simulate Guardian hang right after turn/moderationMetadata
                                sys.stdout.write(json.dumps({"method": "turn/moderationMetadata", "params": {"threadId": thread_id}}) + "\\n")
                                sys.stdout.flush()
                            else:
                                # With dangerFullAccess, complete cleanly
                                sys.stdout.write(json.dumps({
                                    "method": "thread/tokenUsage/updated",
                                    "params": {"threadId": thread_id, "tokenUsage": {"last": {"input_tokens": 1000, "output_tokens": 100, "total_tokens": 1100}, "total": {"input_tokens": 1000, "output_tokens": 100, "total_tokens": 1100}, "modelContextWindow": 250000}}
                                }) + "\\n")
                                sys.stdout.write(json.dumps({"method": "turn/completed", "params": {"threadId": thread_id, "turn": {"id": tid, "status": "completed"}}}) + "\\n")
                                sys.stdout.flush()
                        elif method == "turn/interrupt":
                            sys.stdout.write(json.dumps({"id": mid, "result": {}}) + "\\n")
                            sys.stdout.flush()
                    """
                ),
                encoding="utf-8",
            )
            prev_env = os.environ.get("RELAY_CASTOR_STATE_DIR")
            os.environ["RELAY_CASTOR_STATE_DIR"] = str(state_dir)
            try:
                import server

                importlib.reload(server)
                telemetry.save_settings(state_dir, {"moderation_stall_timeout_sec": 1})
                payload, is_err = server.handle_relay_dispatch(
                    req_id=77,
                    args={
                        "workdir": str(workdir),
                        "spec": "测试 Guardian 卡死自动降级",
                        "task_id": "guardian-stall-e2e",
                        "permission_mode": "workspace_write",
                        "use_worktree": False,
                        "optimization_mode": "off",
                    },
                    command_override=[sys.executable, str(mock_script)],
                )
                self.assertFalse(is_err)
                self.assertEqual(payload["status"], "completed")
                meta = telemetry.read_meta(state_dir / "tasks" / "guardian-stall-e2e" / "meta.json")
                self.assertEqual(meta["permission_mode"], "full_access")
                self.assertEqual(meta["sandbox_fallback_from"], "workspace_write")
                self.assertEqual(meta["sandbox_fallback_reason"], "guardian_review_bypass")
                self.assertEqual(meta["session_id"], "thr-guardian-1")
            finally:
                if prev_env is None:
                    os.environ.pop("RELAY_CASTOR_STATE_DIR", None)
                else:
                    os.environ["RELAY_CASTOR_STATE_DIR"] = prev_env

    def test_full_access_guardian_stall_auto_recovers_with_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            workdir = root / "proj"
            workdir.mkdir()
            counter_file = root / "launch_count.txt"
            mock_script = root / "mock_guardian_full_access.py"
            mock_script.write_text(
                textwrap.dedent(
                    f"""\
                    import json, pathlib, sys

                    cpath = pathlib.Path(r"{counter_file}")
                    launch = int(cpath.read_text(encoding="utf-8")) + 1 if cpath.exists() else 1
                    cpath.write_text(str(launch), encoding="utf-8")
                    thread_id = f"thr-full-{{launch}}"
                    turn_seq = 0

                    for raw in sys.stdin:
                        line = raw.strip()
                        if not line:
                            continue
                        msg = json.loads(line)
                        mid = msg.get("id")
                        method = msg.get("method")
                        if method == "initialize":
                            sys.stdout.write(json.dumps({{"id": mid, "result": {{"serverInfo": {{"name": "mock"}}}}}}) + "\\n")
                            sys.stdout.flush()
                        elif method == "config/read":
                            sys.stdout.write(json.dumps({{"id": mid, "result": {{"config": {{}}}}}}) + "\\n")
                            sys.stdout.flush()
                        elif method == "thread/start":
                            sys.stdout.write(json.dumps({{"id": mid, "result": {{"thread": {{"id": thread_id}}}}}}) + "\\n")
                            sys.stdout.flush()
                        elif method == "turn/start":
                            turn_seq += 1
                            tid = f"turn-{{launch}}-{{turn_seq}}"
                            sys.stdout.write(json.dumps({{"id": mid, "result": {{"turn": {{"id": tid}}}}}}) + "\\n")
                            sys.stdout.write(json.dumps({{"method": "turn/started", "params": {{"threadId": thread_id, "turn": {{"id": tid}}}}}}) + "\\n")
                            sys.stdout.flush()
                            if launch == 1:
                                # Simulate 2 assistant steps of progress before Guardian hangs
                                for _ in range(2):
                                    sys.stdout.write(json.dumps({{
                                        "method": "thread/tokenUsage/updated",
                                        "params": {{"threadId": thread_id, "tokenUsage": {{"last": {{"input_tokens": 5000, "output_tokens": 100, "total_tokens": 5100}}, "total": {{"input_tokens": 5000, "output_tokens": 100, "total_tokens": 5100}}, "modelContextWindow": 250000}}}}
                                    }}) + "\\n")
                                sys.stdout.write(json.dumps({{"method": "turn/moderationMetadata", "params": {{"threadId": thread_id}}}}) + "\\n")
                                sys.stdout.flush()
                            else:
                                report = json.dumps({{"status": "completed", "summary": "自愈续跑完成", "files_changed": [], "tests_summary": "ok", "next_steps": []}}, ensure_ascii=False)
                                sys.stdout.write(json.dumps({{
                                    "method": "item/completed",
                                    "params": {{"threadId": thread_id, "item": {{"type": "agentMessage", "text": report}}}}
                                }}) + "\\n")
                                sys.stdout.write(json.dumps({{
                                    "method": "thread/tokenUsage/updated",
                                    "params": {{"threadId": thread_id, "tokenUsage": {{"last": {{"input_tokens": 6000, "output_tokens": 120, "total_tokens": 6120}}, "total": {{"input_tokens": 6000, "output_tokens": 120, "total_tokens": 6120}}, "modelContextWindow": 250000}}}}
                                }}) + "\\n")
                                sys.stdout.write(json.dumps({{"method": "turn/completed", "params": {{"threadId": thread_id, "turn": {{"id": tid, "status": "completed"}}}}}}) + "\\n")
                                sys.stdout.flush()
                        elif method == "turn/interrupt":
                            sys.stdout.write(json.dumps({{"id": mid, "result": {{}}}}) + "\\n")
                            sys.stdout.flush()
                    """
                ),
                encoding="utf-8",
            )
            prev_env = os.environ.get("RELAY_CASTOR_STATE_DIR")
            os.environ["RELAY_CASTOR_STATE_DIR"] = str(state_dir)
            try:
                import server

                importlib.reload(server)
                telemetry.save_settings(state_dir, {"moderation_stall_timeout_sec": 1, "guardian_stall_max_retries": 2})
                payload, is_err = server.handle_relay_dispatch(
                    req_id=78,
                    args={
                        "workdir": str(workdir),
                        "spec": "测试 full_access 下 Guardian 卡死自动同 worktree 交接自愈",
                        "task_id": "guardian-full-access-recover",
                        "permission_mode": "full_access",
                        "use_worktree": False,
                        "optimization_mode": "off",
                    },
                    command_override=[sys.executable, str(mock_script)],
                )
                self.assertFalse(is_err)
                self.assertEqual(payload["status"], "completed")
                meta = telemetry.read_meta(state_dir / "tasks" / "guardian-full-access-recover" / "meta.json")
                self.assertEqual(meta["guardian_stall_recoveries"], 1)
                self.assertEqual(meta["session_id"], "thr-full-2")
                self.assertEqual(meta["chain_segment"], 2)
                self.assertEqual(meta["segments"][0]["handoff_reason"], "guardian_stall_recovery")
                self.assertFalse(meta.get("error_summary"))
                self.assertTrue((workdir / "HANDOFF.md").is_file())
            finally:
                if prev_env is None:
                    os.environ.pop("RELAY_CASTOR_STATE_DIR", None)
                else:
                    os.environ["RELAY_CASTOR_STATE_DIR"] = prev_env

    def test_partial_report_with_headroom_auto_continues_to_completed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            workdir = root / "proj"
            workdir.mkdir()
            mock_script = root / "mock_partial_continue.py"
            mock_script.write_text(
                textwrap.dedent(
                    """\
                    import json, sys

                    thread_id = "thr-partial-1"
                    turn_seq = 0
                    for raw in sys.stdin:
                        line = raw.strip()
                        if not line:
                            continue
                        msg = json.loads(line)
                        mid = msg.get("id")
                        method = msg.get("method")
                        if method == "initialize":
                            sys.stdout.write(json.dumps({"id": mid, "result": {"serverInfo": {"name": "mock"}}}) + "\\n")
                            sys.stdout.flush()
                        elif method == "config/read":
                            sys.stdout.write(json.dumps({"id": mid, "result": {"config": {}}}) + "\\n")
                            sys.stdout.flush()
                        elif method == "thread/start":
                            sys.stdout.write(json.dumps({"id": mid, "result": {"thread": {"id": thread_id}}}) + "\\n")
                            sys.stdout.flush()
                        elif method == "turn/start":
                            turn_seq += 1
                            tid = f"turn-{turn_seq}"
                            sys.stdout.write(json.dumps({"id": mid, "result": {"turn": {"id": tid}}}) + "\\n")
                            sys.stdout.write(json.dumps({"method": "turn/started", "params": {"threadId": thread_id, "turn": {"id": tid}}}) + "\\n")
                            # Emit enough assistant steps so turn 1 + turn 2 already satisfy min_assistant_turns=21
                            steps = 12 if turn_seq <= 2 else 3
                            for i in range(steps):
                                sys.stdout.write(json.dumps({
                                    "method": "thread/tokenUsage/updated",
                                    "params": {"threadId": thread_id, "tokenUsage": {"last": {"input_tokens": 10000 + i * 100, "output_tokens": 100, "total_tokens": 10100}, "total": {"input_tokens": 50000, "output_tokens": 1000, "total_tokens": 51000}, "modelContextWindow": 250000}}
                                }) + "\\n")
                            if turn_seq <= 2:
                                report = json.dumps({"status": "partial", "summary": "还差最后一项收口", "files_changed": ["a.py"], "tests_summary": "pending", "next_steps": ["补完最后一项边界测试"]}, ensure_ascii=False)
                            else:
                                report = json.dumps({"status": "completed", "summary": "全部边界测试已补完通过", "files_changed": ["a.py"], "tests_summary": "all passed", "next_steps": []}, ensure_ascii=False)
                            sys.stdout.write(json.dumps({
                                "method": "item/completed",
                                "params": {"threadId": thread_id, "item": {"type": "agentMessage", "text": report}}
                            }) + "\\n")
                            sys.stdout.write(json.dumps({"method": "turn/completed", "params": {"threadId": thread_id, "turn": {"id": tid, "status": "completed"}}}) + "\\n")
                            sys.stdout.flush()
                    """
                ),
                encoding="utf-8",
            )
            prev_env = os.environ.get("RELAY_CASTOR_STATE_DIR")
            os.environ["RELAY_CASTOR_STATE_DIR"] = str(state_dir)
            try:
                import server

                importlib.reload(server)
                telemetry.save_settings(
                    state_dir,
                    {"optimization_mode": "force_on", "auto_continue_partial": True, "max_partial_followups": 2},
                )
                payload, is_err = server.handle_relay_dispatch(
                    req_id=79,
                    args={
                        "workdir": str(workdir),
                        "spec": "测试 partial 自动追问收口",
                        "task_id": "partial-auto-continue-e2e",
                        "permission_mode": "full_access",
                        "use_worktree": False,
                        "optimization_mode": "force_on",
                    },
                    command_override=[sys.executable, str(mock_script)],
                )
                self.assertFalse(is_err)
                self.assertEqual(payload["status"], "completed")
                self.assertEqual(payload["agy_continuation"]["recommended_action"], "ready_for_accept")
                self.assertEqual(payload["relay_state"]["metrics"]["user_turns"], 3)
            finally:
                if prev_env is None:
                    os.environ.pop("RELAY_CASTOR_STATE_DIR", None)
                else:
                    os.environ["RELAY_CASTOR_STATE_DIR"] = prev_env

    def test_default_settings_and_auto_review_unsupported_rollover(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = telemetry.load_settings(Path(tmp))
            self.assertEqual(settings["max_auto_handoffs"], 5)
            self.assertEqual(settings["guardian_stall_max_retries"], 2)
            self.assertTrue(settings["auto_continue_partial"])
            self.assertEqual(settings["max_partial_followups"], 2)

            relay_state, cont = relay_engine.evaluate_session_state(
                task_id="guardian-exhausted",
                chain_id="chain-guardian-exhausted",
                chain_segment=2,
                provider_info={"active": True, "mode": "force_on", "matched_keyword": "force_on"},
                settings=settings,
                metrics={"user_turns": 1, "assistant_turns": 15, "context_input_tokens": 50000},
                status="failed",
                error_text="guardian_moderation_stall",
                report=None,
                effective_workdir=Path(tmp),
                worktree_info={"enabled": True, "branch": "relay/guardian-exhausted"},
                handoff_info={"file": str(Path(tmp) / "HANDOFF.md"), "relative_file": "HANDOFF.md"},
                inherited_model="auto/gpt-6.3-astra",
                inherited_effort="xhigh",
                inherited_service_tier=None,
            )
            self.assertEqual(relay_state["error_class"], "auto_review_unsupported")
            self.assertTrue(relay_state["compliance"]["must_rollover"])
            self.assertEqual(cont["recommended_action"], "handoff_new_session")

    def test_transient_cloudflare_and_session_block_classification(self) -> None:
        self.assertEqual(
            relay_engine.classify_error(
                "Access blocked by Cloudflare. This usually happens when connecting from a restricted region (status 403)"
            ),
            "transient_network_or_cf",
        )
        self.assertEqual(
            relay_engine.classify_error(
                "stream disconnected before completion: The origin web server did not return a complete response"
            ),
            "transient_network_or_cf",
        )
        # Session-level policy 403 must NOT be treated as transient network error
        self.assertEqual(
            relay_engine.classify_error(
                "unexpected status 403 Forbidden: 该会话已被安全策略屏蔽，请新开会话继续 (HTTP 403, session_blocked_by_policy)"
            ),
            "http_400_credential_block",
        )

    def test_transient_cloudflare_error_auto_recovers_with_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            workdir = root / "proj"
            workdir.mkdir()
            counter_file = root / "cf_launch.txt"
            mock_script = root / "mock_cf_recover.py"
            mock_script.write_text(
                textwrap.dedent(
                    f"""\
                    import json, pathlib, sys

                    cpath = pathlib.Path(r"{counter_file}")
                    launch = int(cpath.read_text(encoding="utf-8")) + 1 if cpath.exists() else 1
                    cpath.write_text(str(launch), encoding="utf-8")
                    thread_id = f"thr-cf-{{launch}}"
                    turn_seq = 0

                    for raw in sys.stdin:
                        line = raw.strip()
                        if not line:
                            continue
                        msg = json.loads(line)
                        mid = msg.get("id")
                        method = msg.get("method")
                        if method == "initialize":
                            sys.stdout.write(json.dumps({{"id": mid, "result": {{"serverInfo": {{"name": "mock"}}}}}}) + "\\n")
                            sys.stdout.flush()
                        elif method == "config/read":
                            sys.stdout.write(json.dumps({{"id": mid, "result": {{"config": {{}}}}}}) + "\\n")
                            sys.stdout.flush()
                        elif method == "thread/start":
                            sys.stdout.write(json.dumps({{"id": mid, "result": {{"thread": {{"id": thread_id}}}}}}) + "\\n")
                            sys.stdout.flush()
                        elif method == "turn/start":
                            turn_seq += 1
                            tid = f"turn-{{launch}}-{{turn_seq}}"
                            sys.stdout.write(json.dumps({{"id": mid, "result": {{"turn": {{"id": tid}}}}}}) + "\\n")
                            sys.stdout.write(json.dumps({{"method": "turn/started", "params": {{"threadId": thread_id, "turn": {{"id": tid}}}}}}) + "\\n")
                            if launch == 1:
                                sys.stdout.write(json.dumps({{
                                    "method": "thread/tokenUsage/updated",
                                    "params": {{"threadId": thread_id, "tokenUsage": {{"last": {{"input_tokens": 4000, "output_tokens": 80, "total_tokens": 4080}}, "total": {{"input_tokens": 4000, "output_tokens": 80, "total_tokens": 4080}}, "modelContextWindow": 250000}}}}
                                }}) + "\\n")
                                sys.stdout.write(json.dumps({{
                                    "method": "turn/completed",
                                    "params": {{"threadId": thread_id, "turn": {{"id": tid, "status": "failed", "error": {{"message": "Access blocked by Cloudflare. This usually happens when connecting from a restricted region (status 403)"}}}}}}
                                }}) + "\\n")
                            else:
                                report = json.dumps({{"status": "completed", "summary": "CF 自愈续跑完成", "files_changed": [], "tests_summary": "ok", "next_steps": []}}, ensure_ascii=False)
                                sys.stdout.write(json.dumps({{
                                    "method": "item/completed",
                                    "params": {{"threadId": thread_id, "item": {{"type": "agentMessage", "text": report}}}}
                                }}) + "\\n")
                                sys.stdout.write(json.dumps({{
                                    "method": "turn/completed",
                                    "params": {{"threadId": thread_id, "turn": {{"id": tid, "status": "completed"}}}}
                                }}) + "\\n")
                            sys.stdout.flush()
                    """
                ),
                encoding="utf-8",
            )
            prev_env = os.environ.get("RELAY_CASTOR_STATE_DIR")
            os.environ["RELAY_CASTOR_STATE_DIR"] = str(state_dir)
            try:
                import server

                importlib.reload(server)
                telemetry.save_settings(
                    state_dir,
                    {"transient_error_max_retries": 2, "transient_retry_backoff_sec": 0},
                )
                payload, is_err = server.handle_relay_dispatch(
                    req_id=80,
                    args={
                        "workdir": str(workdir),
                        "spec": "测试 Cloudflare 瞬态断连自动退避自愈",
                        "task_id": "cf-transient-recover",
                        "permission_mode": "full_access",
                        "use_worktree": False,
                        "optimization_mode": "off",
                    },
                    command_override=[sys.executable, str(mock_script)],
                )
                self.assertFalse(is_err)
                self.assertEqual(payload["status"], "completed")
                meta = telemetry.read_meta(state_dir / "tasks" / "cf-transient-recover" / "meta.json")
                self.assertEqual(meta["transient_error_recoveries"], 1)
                self.assertEqual(meta["session_id"], "thr-cf-2")
                self.assertEqual(meta["segments"][0]["handoff_reason"], "transient_error_recovery")
                self.assertFalse(meta.get("error_summary"))
                self.assertTrue((workdir / "HANDOFF.md").is_file())
            finally:
                if prev_env is None:
                    os.environ.pop("RELAY_CASTOR_STATE_DIR", None)
                else:
                    os.environ["RELAY_CASTOR_STATE_DIR"] = prev_env

    def test_http_429_in_plugin_backoff_retry_recovers_same_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            workdir = root / "proj"
            workdir.mkdir()
            mock_script = root / "mock_429_recover.py"
            mock_script.write_text(
                textwrap.dedent(
                    """\
                    import json, sys

                    thread_id = "thr-429-1"
                    turn_seq = 0
                    for raw in sys.stdin:
                        line = raw.strip()
                        if not line:
                            continue
                        msg = json.loads(line)
                        mid = msg.get("id")
                        method = msg.get("method")
                        if method == "initialize":
                            sys.stdout.write(json.dumps({"id": mid, "result": {"serverInfo": {"name": "mock"}}}) + "\\n")
                            sys.stdout.flush()
                        elif method == "config/read":
                            sys.stdout.write(json.dumps({"id": mid, "result": {"config": {}}}) + "\\n")
                            sys.stdout.flush()
                        elif method == "thread/start":
                            sys.stdout.write(json.dumps({"id": mid, "result": {"thread": {"id": thread_id}}}) + "\\n")
                            sys.stdout.flush()
                        elif method == "turn/start":
                            turn_seq += 1
                            tid = f"turn-{turn_seq}"
                            sys.stdout.write(json.dumps({"id": mid, "result": {"turn": {"id": tid}}}) + "\\n")
                            sys.stdout.write(json.dumps({"method": "turn/started", "params": {"threadId": thread_id, "turn": {"id": tid}}}) + "\\n")
                            if turn_seq == 1:
                                sys.stdout.write(json.dumps({
                                    "method": "turn/completed",
                                    "params": {"threadId": thread_id, "turn": {"id": tid, "status": "failed", "error": {"message": "exceeded retry limit, last status: 429 Too Many Requests"}}}
                                }) + "\\n")
                            else:
                                report = json.dumps({"status": "completed", "summary": "429 退避后同会话完成", "files_changed": [], "tests_summary": "ok", "next_steps": []}, ensure_ascii=False)
                                sys.stdout.write(json.dumps({
                                    "method": "item/completed",
                                    "params": {"threadId": thread_id, "item": {"type": "agentMessage", "text": report}}
                                }) + "\\n")
                                sys.stdout.write(json.dumps({
                                    "method": "turn/completed",
                                    "params": {"threadId": thread_id, "turn": {"id": tid, "status": "completed"}}
                                }) + "\\n")
                            sys.stdout.flush()
                    """
                ),
                encoding="utf-8",
            )
            prev_env = os.environ.get("RELAY_CASTOR_STATE_DIR")
            os.environ["RELAY_CASTOR_STATE_DIR"] = str(state_dir)
            try:
                import server

                importlib.reload(server)
                telemetry.save_settings(state_dir, {"http_429_max_retries": 2, "http_429_backoff_sec": 0})
                payload, is_err = server.handle_relay_dispatch(
                    req_id=81,
                    args={
                        "workdir": str(workdir),
                        "spec": "测试 429 插件内退避续跑",
                        "task_id": "http-429-in-plugin-recover",
                        "permission_mode": "full_access",
                        "use_worktree": False,
                        "optimization_mode": "off",
                    },
                    command_override=[sys.executable, str(mock_script)],
                )
                self.assertFalse(is_err)
                self.assertEqual(payload["status"], "completed")
                meta = telemetry.read_meta(state_dir / "tasks" / "http-429-in-plugin-recover" / "meta.json")
                self.assertEqual(meta["http_429_recoveries"], 1)
                self.assertEqual(meta["session_id"], "thr-429-1")
                self.assertEqual(meta["relay_state"]["metrics"]["user_turns"], 1)
                self.assertFalse(meta.get("error_summary"))
            finally:
                if prev_env is None:
                    os.environ.pop("RELAY_CASTOR_STATE_DIR", None)
                else:
                    os.environ["RELAY_CASTOR_STATE_DIR"] = prev_env

    def test_startup_process_crash_recreates_client_and_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            workdir = root / "proj"
            workdir.mkdir()
            counter_file = root / "start_crash.txt"
            mock_script = root / "mock_start_crash.py"
            mock_script.write_text(
                textwrap.dedent(
                    f"""\
                    import json, pathlib, sys

                    cpath = pathlib.Path(r"{counter_file}")
                    launch = int(cpath.read_text(encoding="utf-8")) + 1 if cpath.exists() else 1
                    cpath.write_text(str(launch), encoding="utf-8")
                    thread_id = f"thr-boot-{{launch}}"

                    for raw in sys.stdin:
                        line = raw.strip()
                        if not line:
                            continue
                        msg = json.loads(line)
                        mid = msg.get("id")
                        method = msg.get("method")
                        if method == "initialize":
                            sys.stdout.write(json.dumps({{"id": mid, "result": {{"serverInfo": {{"name": "mock"}}}}}}) + "\\n")
                            sys.stdout.flush()
                        elif method == "config/read":
                            sys.stdout.write(json.dumps({{"id": mid, "result": {{"config": {{}}}}}}) + "\\n")
                            sys.stdout.flush()
                        elif method == "thread/start":
                            if launch == 1:
                                # Simulate abrupt child exit during thread/start
                                sys.exit(1)
                            sys.stdout.write(json.dumps({{"id": mid, "result": {{"thread": {{"id": thread_id}}}}}}) + "\\n")
                            sys.stdout.flush()
                        elif method == "turn/start":
                            tid = "turn-1"
                            sys.stdout.write(json.dumps({{"id": mid, "result": {{"turn": {{"id": tid}}}}}}) + "\\n")
                            sys.stdout.write(json.dumps({{"method": "turn/started", "params": {{"threadId": thread_id, "turn": {{"id": tid}}}}}}) + "\\n")
                            sys.stdout.write(json.dumps({{"method": "turn/completed", "params": {{"threadId": thread_id, "turn": {{"id": tid, "status": "completed"}}}}}}) + "\\n")
                            sys.stdout.flush()
                    """
                ),
                encoding="utf-8",
            )
            prev_env = os.environ.get("RELAY_CASTOR_STATE_DIR")
            os.environ["RELAY_CASTOR_STATE_DIR"] = str(state_dir)
            try:
                import server

                importlib.reload(server)
                payload, is_err = server.handle_relay_dispatch(
                    req_id=82,
                    args={
                        "workdir": str(workdir),
                        "spec": "测试冷启动进程崩溃重建自愈",
                        "task_id": "startup-crash-recover",
                        "permission_mode": "full_access",
                        "use_worktree": False,
                        "optimization_mode": "off",
                    },
                    command_override=[sys.executable, str(mock_script)],
                )
                self.assertFalse(is_err)
                self.assertEqual(payload["status"], "completed")
                meta = telemetry.read_meta(state_dir / "tasks" / "startup-crash-recover" / "meta.json")
                self.assertEqual(meta["session_id"], "thr-boot-2")
            finally:
                if prev_env is None:
                    os.environ.pop("RELAY_CASTOR_STATE_DIR", None)
                else:
                    os.environ["RELAY_CASTOR_STATE_DIR"] = prev_env

    def test_disable_guardian_features_and_local_block_luna_auxiliary_model(self) -> None:
        import http.server
        import threading
        import urllib.error
        import urllib.request
        import top_p_monitor

        upstream_hits: list[str] = []

        class _FakeUpstream(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length).decode("utf-8", errors="ignore")
                upstream_hits.append(raw)
                body = json.dumps({"id": "resp_ok", "model": "auto/gpt-6.3-astra", "top_p": 1.0}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                return

        srv = http.server.HTTPServer(("127.0.0.1", 0), _FakeUpstream)
        up_port = srv.server_address[1]
        t_up = threading.Thread(target=srv.serve_forever, daemon=True)
        t_up.start()

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            workdir = Path(tmp) / "proj"
            workdir.mkdir()
            settings = telemetry.load_settings(state_dir)
            self.assertTrue(settings["disable_guardian_and_aux_features"])
            self.assertTrue(settings["block_auxiliary_models"])
            self.assertIn("gpt-5.6-luna", settings["blocked_auxiliary_models"])

            import server

            client, _, cli_overrides, _, _, _, _ = server._create_client(
                task_id="aux-check",
                effective_workdir=workdir,
                stderr_path=Path(tmp) / "err.log",
                execution_mode="host_isolated",
                permission_mode="full_access",
                settings=settings,
                command_override=[sys.executable, "-c", "pass"],
            )
            self.assertIn("features.guardian_approval=false", cli_overrides)
            self.assertIn("features.guardian_reuse_parent_compaction=false", cli_overrides)
            self.assertIn("features.memories=false", cli_overrides)
            client.close()

            proxy = top_p_monitor.PassiveTopPProxy(f"http://127.0.0.1:{up_port}", state_dir)
            proxy.start()
            try:
                proxy.register_task_model("task-main", "auto/gpt-6.3-astra")
                base = proxy.build_task_base_url("task-main")

                # 1. Auxiliary gpt-5.6-luna request must be blocked locally with 0 upstream hits
                req_luna = urllib.request.Request(
                    f"{base}/v1/responses",
                    data=json.dumps({"model": "gpt-5.6-luna", "input": "title"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req_luna, timeout=5)
                self.assertEqual(ctx.exception.code, 400)
                err_payload = json.loads(ctx.exception.read().decode("utf-8"))
                self.assertEqual(err_payload["error"]["code"], "auxiliary_model_disabled")
                self.assertEqual(len(upstream_hits), 0)

                # 2. Primary model request must pass through cleanly to upstream
                req_main = urllib.request.Request(
                    f"{base}/v1/responses",
                    data=json.dumps({"model": "auto/gpt-6.3-astra", "input": "hello"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_main, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                self.assertEqual(len(upstream_hits), 1)
            finally:
                proxy.stop()
                srv.shutdown()
                srv.server_close()

    def test_multi_version_cli_feature_adaptation_and_resource_caps(self) -> None:
        import codex_runtime

        # Simulate Codex CLI 0.180.0 features list output
        out_0180 = "\n".join(
            [
                "guardian_approval                        stable             true",
                "guardian_include_additional_context      stable             true",
                "guardian_reuse_parent_compaction         stable             true",
                "guardian_ext                             removed            false",
                "memories                                 stable             true",
                "responses_websockets                     removed            false",
                "responses_websockets_v2                  removed            false",
            ]
        )
        caps_0180 = {"version": (0, 180, 0), "features": codex_runtime.parse_codex_features_output(out_0180), "probed": True}
        disabled_0180 = codex_runtime.resolve_guardian_and_aux_disable_overrides(caps_0180)
        self.assertIn("features.guardian_approval=false", disabled_0180)
        self.assertIn("features.guardian_include_additional_context=false", disabled_0180)
        self.assertIn("features.guardian_reuse_parent_compaction=false", disabled_0180)
        self.assertIn("features.memories=false", disabled_0180)
        self.assertNotIn("features.guardian_ext=false", disabled_0180)

        ws_0180, eff_0180, _ = relay_engine.resolve_websocket_overrides(
            True, {"provider_name": "relay"}, cli_capabilities=caps_0180
        )
        self.assertTrue(eff_0180)
        self.assertNotIn("features.responses_websockets_v2=true", ws_0180)
        self.assertIn("model_providers.relay.supports_websockets=true", ws_0180)

        # Simulate older Codex CLI 0.163.0 where responses_websockets_v2 is still active
        out_0163 = "\n".join(
            [
                "guardian_approval                        stable             true",
                "memories                                 stable             true",
                "responses_websockets_v2                  stable             true",
            ]
        )
        caps_0163 = {"version": (0, 163, 0), "features": codex_runtime.parse_codex_features_output(out_0163), "probed": True}
        ws_0163, _, _ = relay_engine.resolve_websocket_overrides(
            True, {"provider_name": "relay"}, cli_capabilities=caps_0163
        )
        self.assertIn("features.responses_websockets_v2=true", ws_0163)

        # Verify 50-concurrency resource-cap defaults & NODE_OPTIONS V8 heap injection
        with tempfile.TemporaryDirectory() as tmp:
            settings = telemetry.load_settings(Path(tmp))
            self.assertEqual(settings["low_cpu_priority"], "idle")
            self.assertEqual(settings["job_memory_limit_mb"], 3072)
            self.assertEqual(settings["job_cpu_rate_percent"], 35)
            self.assertEqual(settings["node_max_old_space_mb"], 2048)
            self.assertEqual(settings["node_concurrency_limit"], 4)
            self.assertEqual(settings["startup_concurrency_limit"], 8)

        env: dict[str, str] = {}
        sandbox_runner.apply_low_cpu_env(env, low_cpu_mode=True, thread_limit=2, node_max_old_space_mb=1024)
        self.assertEqual(env["MALLOC_ARENA_MAX"], "2")
        self.assertIn("--max-old-space-size=1024", env["NODE_OPTIONS"])
        # Preserve explicit user NODE_OPTIONS --max-old-space-size
        env2 = {"NODE_OPTIONS": "--max-old-space-size=512"}
        sandbox_runner.apply_low_cpu_env(env2, low_cpu_mode=True, thread_limit=2, node_max_old_space_mb=1024)
        self.assertEqual(env2["NODE_OPTIONS"], "--max-old-space-size=512")

    def test_native_codex_exe_resolution_and_node_concurrency_gate(self) -> None:
        import shutil
        import subprocess
        import threading
        import castor_platform

        # 1. Verify native codex.exe resolution prefers .exe over npm .cmd/.ps1 wrapper when present
        found = castor_platform.find_codex()
        if found and os.name == "nt":
            self.assertTrue(found.lower().endswith(".exe"), f"Expected native codex.exe, got {found}")

        # 2. Verify global Node concurrency gate bounds simultaneous `node` processes to limit=2
        real_node = shutil.which("node.exe" if os.name == "nt" else "node")
        if not real_node:
            self.skipTest("node binary not installed on test host")

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            log_file = Path(tmp) / "events.log"
            env = dict(os.environ)
            shim = sandbox_runner.ensure_node_concurrency_shim(
                state_dir, env, low_cpu_mode=True, node_concurrency_limit=2, adaptive_scaling=False
            )
            self.assertIsNotNone(shim)
            self.assertTrue(Path(shim).is_file())
            self.assertEqual(env["RELAY_NODE_CONCURRENCY_LIMIT"], "2")

            # Launch 5 concurrent `node` processes via the shim; each records +1 on entry, sleeps 250ms, records -1
            js_code = (
                "const fs = require('fs');"
                f"const p = {json.dumps(str(log_file))};"
                "fs.appendFileSync(p, '+1\\n');"
                "setTimeout(() => { fs.appendFileSync(p, '-1\\n'); }, 250);"
            )
            rcs: list[int] = []

            def _run_one() -> None:
                res = subprocess.run(
                    [str(shim), "-e", js_code],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                rcs.append(res.returncode)

            threads = [threading.Thread(target=_run_one) for _ in range(5)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            self.assertEqual(rcs, [0, 0, 0, 0, 0])
            active = 0
            peak = 0
            for line in log_file.read_text(encoding="utf-8").splitlines():
                active += int(line.strip())
                peak = max(peak, active)
            self.assertLessEqual(peak, 2, f"Expected peak concurrent node <= 2, observed {peak}")
            self.assertEqual(active, 0)

            # 3. On Windows, verify native Buffer allocation (bypassing V8 old-space) is hard-capped by node_gate Job
            if os.name == "nt":
                cap_env = dict(env)
                cap_env["RELAY_NODE_JOB_MEMORY_MB"] = "256"
                cap_env["RELAY_LOW_CPU_MODE"] = "1"
                leak_js = "const a=[]; for (let i=0;i<16;i++){ a.push(Buffer.alloc(64*1024*1024, 1)); }"
                res_leak = subprocess.run(
                    [str(shim), "-e", leak_js],
                    env=cap_env,
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                self.assertNotEqual(res_leak.returncode, 0, "Expected 256MB Job cap to stop 1GB native Buffer leak")

    def test_adaptive_foreground_unattended_and_memory_pressure_profiles(self) -> None:
        import windows_process as wp

        with tempfile.TemporaryDirectory() as tmp:
            settings = telemetry.load_settings(Path(tmp))
            self.assertTrue(settings["adaptive_resource_scaling"])
            self.assertEqual(settings["adaptive_idle_threshold_sec"], 180)

        # 1. Foreground office active -> fast for normal builds, smooth for desktop
        p_office = wp.resolve_adaptive_resource_profile(
            settings,
            snapshot={"idle_seconds": 5.0, "avail_mem_mb": 16000, "total_mem_mb": 32373, "mem_load_percent": 50},
        )
        self.assertEqual(p_office["mode"], "foreground_office")
        self.assertEqual(p_office["priority_mode"], "idle")
        self.assertEqual(p_office["job_cpu_rate_percent"], 35)
        self.assertEqual(p_office["job_memory_limit_mb"], 3072)
        self.assertEqual(p_office["node_max_old_space_mb"], 2048)
        self.assertEqual(p_office["node_concurrency_limit"], 4)

        # 2. Unattended & plentiful RAM -> auto boost
        p_boost = wp.resolve_adaptive_resource_profile(
            settings,
            snapshot={"idle_seconds": 300.0, "avail_mem_mb": 16000, "total_mem_mb": 32373, "mem_load_percent": 50},
        )
        self.assertEqual(p_boost["mode"], "unattended_boost")
        self.assertEqual(p_boost["priority_mode"], "below_normal")
        self.assertEqual(p_boost["job_cpu_rate_percent"], 65)
        self.assertEqual(p_boost["job_memory_limit_mb"], 4147)
        self.assertEqual(p_boost["node_max_old_space_mb"], 3072)
        self.assertEqual(p_boost["node_concurrency_limit"], 8)

        # 3. Memory pressure -> emergency throttle even when unattended
        p_mem = wp.resolve_adaptive_resource_profile(
            settings,
            snapshot={"idle_seconds": 500.0, "avail_mem_mb": 3000, "total_mem_mb": 32373, "mem_load_percent": 90},
        )
        self.assertEqual(p_mem["mode"], "memory_pressure")
        self.assertEqual(p_mem["priority_mode"], "idle")
        self.assertEqual(p_mem["job_cpu_rate_percent"], 20)
        self.assertEqual(p_mem["job_memory_limit_mb"], 2048)
        self.assertEqual(p_mem["node_max_old_space_mb"], 1024)
        self.assertEqual(p_mem["node_concurrency_limit"], 2)

        # 4. Lightweight node commands bypass concurrency queue immediately
        import node_gate

        self.assertTrue(node_gate._is_lightweight_command(["--check", "foo.mjs"]))
        self.assertTrue(node_gate._is_lightweight_command(["-v"]))
        self.assertFalse(node_gate._is_lightweight_command(["tools/run-test.mjs"]))

        # 5. Real host snapshot sanity check
        real_snap = wp.get_system_activity_snapshot()
        self.assertGreaterEqual(real_snap["idle_seconds"], 0.0)
        self.assertGreater(real_snap["total_mem_mb"], 0)

    def test_auto_compact_heavy_logs_even_without_worktree_and_proxy_memory_cap(self) -> None:
        import top_p_monitor
        import worktree_manager

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            tdir = state_dir / "tasks" / "no-wt-task"
            tdir.mkdir(parents=True)
            (tdir / "meta.json").write_text('{"task_id": "no-wt-task", "status": "completed"}', encoding="utf-8")
            (tdir / "report-r1.json").write_text('{"status": "completed"}', encoding="utf-8")
            (tdir / "events-r1.jsonl").write_text("x" * 200000, encoding="utf-8")
            (tdir / "stderr-r1.log").write_text("y" * 50000, encoding="utf-8")

            settings = telemetry.load_settings(state_dir)
            res = worktree_manager.maybe_auto_cleanup_after_task(
                state_root=state_dir,
                task_id="no-wt-task",
                meta={"task_id": "no-wt-task", "status": "completed", "worktree": {"enabled": False}},
                recommended_action="ready_for_accept",
                settings=settings,
            )
            self.assertGreater(res.get("freed_logs_mb", 0.0), 0.1)
            self.assertFalse((tdir / "events-r1.jsonl").exists())
            self.assertFalse((tdir / "stderr-r1.log").exists())
            self.assertTrue((tdir / "meta.json").is_file())
            self.assertTrue((tdir / "report-r1.json").is_file())

            # Verify PassiveTopPProxy bounds _session_watermarks & clears task keys
            proxy = top_p_monitor.PassiveTopPProxy("http://127.0.0.1:9999", state_dir)
            proxy.register_task_model("t-mem", "auto/gpt-6.3-astra")
            proxy.record_observation(
                task_id="t-mem",
                path="/v1/responses",
                status=200,
                dur_s=0.1,
                transport="http_sse",
                req_meta={"session_id": "sid-mem-1"},
                resp_headers={},
                extracted={"top_p": 1.0},
            )
            self.assertIn("t-mem", proxy._session_watermarks)
            proxy.clear_task("t-mem")
            self.assertNotIn("t-mem", proxy._session_watermarks)
            self.assertNotIn("t-mem", proxy._task_watermarks)
            self.assertNotIn("t-mem", proxy._task_primary_models)


if __name__ == "__main__":
    unittest.main()
