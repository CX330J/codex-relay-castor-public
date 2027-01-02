"""End-to-end closed-loop tests using mock_app_server.py:
- Hard floor enforcement (user_turns >= 2 AND assistant_turns >= 21)
- Native 80-turn `turn/steer` + Golden Turn-2 + seamless in-server multi-segment auto-handoff
- Native 92-turn `turn/interrupt` redline guard + fallback HANDOFF.md synthesis
- Non-target provider zero-interference passthrough
- Manual `relay_steer` live injection
"""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "mcp"))

import server
import telemetry

MOCK_SERVER_PY = str(ROOT / "tests" / "mock_app_server.py")


class TestClosedLoopE2E(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.state_root = self.base / "state"
        self.workdir = self.base / "project"
        self.workdir.mkdir(parents=True)

        self._orig_state = server.STATE_ROOT
        self._orig_tasks = server.TASKS_ROOT
        self._orig_wt = server.WORKTREES_ROOT
        server.STATE_ROOT = self.state_root
        server.TASKS_ROOT = self.state_root / "tasks"
        server.WORKTREES_ROOT = self.state_root / "worktrees"
        server.TASKS_ROOT.mkdir(parents=True, exist_ok=True)
        server.WORKTREES_ROOT.mkdir(parents=True, exist_ok=True)
        self._saved_env = dict(os.environ)
        self.codex_home = self.base / "codex_home"
        self.codex_home.mkdir(parents=True)
        os.environ["CODEX_HOME"] = str(self.codex_home)

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._saved_env)
        server.STATE_ROOT = self._orig_state
        server.TASKS_ROOT = self._orig_tasks
        server.WORKTREES_ROOT = self._orig_wt
        self._tmp.cleanup()

    def test_early_finish_auto_enforces_2_user_and_gt20_assistant_turns(self) -> None:
        os.environ["MOCK_SCENARIO"] = "early_finish"
        os.environ["MOCK_PROVIDER"] = "local_gateway"
        os.environ["MOCK_BASE_URL"] = "https://api.gateway.example/v1"

        payload, is_err = server.handle_relay_dispatch(
            req_id=1,
            args={"workdir": str(self.workdir), "spec": "实现核心模块并跑测试", "use_worktree": False},
            command_override=[sys.executable, MOCK_SERVER_PY],
        )
        self.assertFalse(is_err)
        metrics = payload["relay_state"]["metrics"]
        self.assertTrue(payload["relay_state"]["active"])
        self.assertEqual(payload["relay_state"]["mode"], "force_on")
        self.assertGreaterEqual(metrics["user_turns"], 2)
        self.assertGreaterEqual(metrics["assistant_turns"], 21)
        self.assertEqual(payload["agy_continuation"]["recommended_action"], "ready_for_accept")

    def test_80_turn_native_steer_golden_turn2_and_in_server_auto_handoff(self) -> None:
        os.environ["MOCK_SCENARIO"] = "steer_80_and_handoff"
        os.environ["MOCK_PROVIDER"] = "relay"
        os.environ["MOCK_BASE_URL"] = "https://api.relay.example/v1"

        payload, is_err = server.handle_relay_dispatch(
            req_id=2,
            args={"workdir": str(self.workdir), "spec": "实现复杂多阶段重构与全套测试", "use_worktree": False},
            command_override=[sys.executable, MOCK_SERVER_PY],
        )
        self.assertFalse(is_err)
        # Segment 1 steered at 80, did Golden Turn 2 (user_turns=2), handed off to Segment 2 automatically!
        self.assertEqual(payload["segments_completed"], 1)
        self.assertEqual(payload["relay_state"]["chain_segment"], 2)
        self.assertGreaterEqual(payload["relay_state"]["metrics"]["user_turns"], 2)
        self.assertGreaterEqual(payload["relay_state"]["metrics"]["assistant_turns"], 21)
        self.assertEqual(payload["agy_continuation"]["recommended_action"], "ready_for_accept")
        self.assertTrue((self.workdir / "HANDOFF.md").is_file())

    def test_redline_92_triggers_native_interrupt_and_blocks_resume(self) -> None:
        os.environ["MOCK_SCENARIO"] = "redline_92_interrupt"
        os.environ["MOCK_PROVIDER"] = "relay"
        os.environ["MOCK_BASE_URL"] = "https://api.relay.example/v1"
        telemetry.save_settings(
            self.state_root,
            {
                "auto_handoff": False,
                "thresholds": {
                    "steer_handoff_turns": 70,
                    "hard_interrupt_turns": 92,
                    "hard_max_turns": 100,
                },
            },
        )

        payload, is_err = server.handle_relay_dispatch(
            req_id=3,
            args={"workdir": str(self.workdir), "task_id": "redline-case", "spec": "长链路深度调试", "use_worktree": False},
            command_override=[sys.executable, MOCK_SERVER_PY],
        )
        self.assertFalse(is_err)
        self.assertGreaterEqual(payload["relay_state"]["metrics"]["assistant_turns"], 92)
        self.assertLess(payload["relay_state"]["metrics"]["assistant_turns"], 100)
        self.assertTrue(payload["relay_state"]["compliance"]["resume_blocked"])
        self.assertEqual(payload["agy_continuation"]["recommended_action"], "handoff_new_session")
        self.assertTrue((self.workdir / "HANDOFF.md").is_file())

        # Attempting relay_resume on locked session must be blocked
        res_block, block_err = server.handle_relay_resume(
            req_id=4,
            args={"task_id": "redline-case", "feedback": "继续"},
            command_override=[sys.executable, MOCK_SERVER_PY],
        )
        self.assertTrue(block_err)
        self.assertTrue(res_block.get("blocked"))
        self.assertEqual(res_block.get("reason"), "resume_blocked_rollover_required")

    def test_non_target_provider_is_zero_interference_passthrough(self) -> None:
        os.environ["MOCK_SCENARIO"] = "passthrough_non_target"
        os.environ["MOCK_PROVIDER"] = "custom_local_llm"
        os.environ["MOCK_BASE_URL"] = "http://127.0.0.1:9999/v1"
        telemetry.save_settings(self.state_root, {"optimization_mode": "auto"})

        payload, is_err = server.handle_relay_dispatch(
            req_id=5,
            args={"workdir": str(self.workdir), "spec": "快速小改动", "use_worktree": False},
            command_override=[sys.executable, MOCK_SERVER_PY],
        )
        self.assertFalse(is_err)
        self.assertFalse(payload["relay_state"]["active"])
        self.assertEqual(payload["relay_state"]["metrics"]["user_turns"], 1)
        self.assertEqual(payload["relay_state"]["metrics"]["assistant_turns"], 5)
        self.assertEqual(payload["agy_continuation"]["recommended_action"], "passthrough")

    def test_manual_relay_steer_injects_live_instruction(self) -> None:
        os.environ["MOCK_SCENARIO"] = "manual_steer_wait"
        os.environ["MOCK_PROVIDER"] = "relay"
        os.environ["MOCK_BASE_URL"] = "https://api.relay.example/v1"
        telemetry.save_settings(self.state_root, {"auto_enforce_min_turns": False})

        result_box: dict = {}

        def runner() -> None:
            result_box["res"] = server.handle_relay_dispatch(
                req_id=6,
                args={"workdir": str(self.workdir), "task_id": "live-steer-1", "spec": "执行长任务", "use_worktree": False},
                command_override=[sys.executable, MOCK_SERVER_PY],
            )

        t = threading.Thread(target=runner, daemon=True)
        t.start()
        steered_ok = False
        for _ in range(40):
            time.sleep(0.05)
            sres, serr = server.handle_relay_steer({"task_id": "live-steer-1", "message": "请立即收敛并输出报告"})
            if not serr and sres.get("steered"):
                steered_ok = True
                break
        t.join(timeout=10)
        self.assertTrue(steered_ok)
        payload, is_err = result_box["res"]
        self.assertFalse(is_err)
        self.assertIn("steered=True", payload["report"]["summary"])

    def test_post_handoff_segment2_still_enforces_2_user_turns_with_concise_turn2(self) -> None:
        """After auto-handoff to Segment 2, even if Turn 1 already hits >20 assistant turns (e.g. 28),
        Segment 2 MUST run a concise Turn 2 so both segments strictly satisfy user_turns >= 2."""
        os.environ["MOCK_SCENARIO"] = "handoff_seg2_high_assistant_turn1"
        os.environ["MOCK_PROVIDER"] = "relay"
        os.environ["MOCK_BASE_URL"] = "https://api.relay.example/v1"

        payload, is_err = server.handle_relay_dispatch(
            req_id=7,
            args={"workdir": str(self.workdir), "spec": "执行跨段交接任务", "use_worktree": False},
            command_override=[sys.executable, MOCK_SERVER_PY],
        )
        self.assertFalse(is_err)
        self.assertEqual(payload["segments_completed"], 1)
        self.assertEqual(payload["relay_state"]["chain_segment"], 2)
        self.assertEqual(payload["relay_state"]["metrics"]["user_turns"], 2)
        self.assertGreaterEqual(payload["relay_state"]["metrics"]["assistant_turns"], 30)
        self.assertEqual(payload["agy_continuation"]["recommended_action"], "ready_for_accept")

    def test_relay_resume_defaults_feedback_when_omitted(self) -> None:
        os.environ["MOCK_SCENARIO"] = "passthrough_non_target"
        os.environ["MOCK_PROVIDER"] = "custom_local_llm"
        os.environ["MOCK_BASE_URL"] = "http://127.0.0.1:9999/v1"
        telemetry.save_settings(self.state_root, {"optimization_mode": "auto"})

        p1, err1 = server.handle_relay_dispatch(
            req_id=8,
            args={"workdir": str(self.workdir), "task_id": "resume-default-fb", "spec": "首轮任务", "use_worktree": False},
            command_override=[sys.executable, MOCK_SERVER_PY],
        )
        self.assertFalse(err1)
        self.assertEqual(p1["status"], "completed")

        p2, err2 = server.handle_relay_resume(
            req_id=9,
            args={"task_id": "resume-default-fb"},
            command_override=[sys.executable, MOCK_SERVER_PY],
        )
        self.assertFalse(err2)
        self.assertEqual(p2["round"], 2)
        self.assertEqual(p2["status"], "completed")

    def test_websocket_startup_unsupported_falls_back_silently_without_error(self) -> None:
        os.environ["MOCK_SCENARIO"] = "ws_startup_unsupported"
        os.environ["MOCK_PROVIDER"] = "custom_local_llm"
        os.environ["MOCK_BASE_URL"] = "http://127.0.0.1:9999/v1"
        telemetry.save_settings(self.state_root, {"optimization_mode": "auto", "enable_websockets": True})

        payload, is_err = server.handle_relay_dispatch(
            req_id=10,
            args={"workdir": str(self.workdir), "spec": "验证 WS 启动不支持时静默回退", "use_worktree": False, "enable_websockets": True},
            command_override=[sys.executable, MOCK_SERVER_PY],
        )
        self.assertFalse(is_err)
        self.assertEqual(payload["status"], "completed")
        self.assertIsNone(payload["error_summary"])
        self.assertFalse(payload["effective_websockets"])
        self.assertEqual(payload["websocket_fallback_reason"], "startup_unsupported")

    def test_websocket_runtime_handshake_fail_falls_back_silently_without_error(self) -> None:
        os.environ["MOCK_SCENARIO"] = "ws_runtime_handshake_fail"
        os.environ["MOCK_PROVIDER"] = "custom_local_llm"
        os.environ["MOCK_BASE_URL"] = "http://127.0.0.1:9999/v1"
        telemetry.save_settings(self.state_root, {"optimization_mode": "auto", "enable_websockets": True})

        payload, is_err = server.handle_relay_dispatch(
            req_id=11,
            args={"workdir": str(self.workdir), "spec": "验证 WS 握手失败时静默回退", "use_worktree": False, "enable_websockets": True},
            command_override=[sys.executable, MOCK_SERVER_PY],
        )
        self.assertFalse(is_err)
        self.assertEqual(payload["status"], "completed")
        self.assertIsNone(payload["error_summary"])
        self.assertFalse(payload["effective_websockets"])
        self.assertEqual(payload["websocket_fallback_reason"], "runtime_handshake_failed")

    def test_close_does_not_deadlock_when_grandchild_holds_stdout_pipe(self) -> None:
        """Regression test: detached grandchild (e.g. hdc.exe) inherits stdout write-end.

        Even after child exits, EOF never arrives on stdout. CodexAppServerClient.close()
        must abort the blocked reader thread via CancelIoEx/CancelSynchronousIo and return
        promptly instead of deadlocking on UCRT/BufferedReader stdout.close().
        """
        import codex_runtime

        r_fd, w_fd = os.pipe()
        stdout_stream = os.fdopen(r_fd, "rb", buffering=0)

        class _ExitedFakeProc:
            def __init__(self, out_stream: object) -> None:
                self.pid = 999999
                self.stdin = None
                self.stdout = out_stream

            def poll(self) -> int:
                return 0

            def wait(self, timeout: float | None = None) -> int:
                return 0

        client = codex_runtime.CodexAppServerClient(command_override=[sys.executable, "-c", "pass"])
        client.proc = _ExitedFakeProc(stdout_stream)  # type: ignore[assignment]
        reader = threading.Thread(target=client._read_loop, name="test-blocked-reader", daemon=True)
        client._reader_thread = reader
        reader.start()
        try:
            # Give reader thread time to enter blocking ReadFile() on the open pipe.
            time.sleep(0.15)
            self.assertTrue(reader.is_alive())

            done = threading.Event()
            t0 = time.monotonic()

            def _do_close() -> None:
                client.close()
                done.set()

            closer = threading.Thread(target=_do_close, daemon=True)
            closer.start()
            self.assertTrue(done.wait(timeout=3.0), "CodexAppServerClient.close() deadlocked on leaked stdout pipe")
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 2.5)
            if os.name == "nt":
                self.assertFalse(reader.is_alive(), "CancelIoEx/CancelSynchronousIo should unblock reader thread on Windows")
        finally:
            try:
                os.close(w_fd)
            except OSError:
                pass
            reader.join(timeout=1.0)
            try:
                stdout_stream.close()
            except OSError:
                pass


if __name__ == "__main__":
    unittest.main()
