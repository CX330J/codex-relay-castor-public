"""Tests for Windows sandbox lock avoidance, automatic safe worktree cleanup, and E2E degraded pause."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
MCP_DIR = TESTS_DIR.parent / "mcp"
sys.path.insert(0, str(MCP_DIR))

import castor_platform
import sandbox_runner
import telemetry
import worktree_manager


def _git(args, cwd):
    res = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True)
    return res.stdout.strip()


class SandboxAndAutoCleanupTests(unittest.TestCase):
    def test_windows_sandbox_override_avoids_elevated_acl_lock(self) -> None:
        with mock.patch.object(sandbox_runner, "WINDOWS", True):
            ov, reason = sandbox_runner.resolve_windows_sandbox_overrides(
                permission_mode="read_only",
                windows_sandbox_mode="auto_safe",
                host_windows_sandbox="elevated",
            )
            self.assertEqual(ov, ["windows.sandbox=unelevated"])
            self.assertIsNotNone(reason)

            ov_full, _ = sandbox_runner.resolve_windows_sandbox_overrides(
                permission_mode="full_access",
                windows_sandbox_mode="auto_safe",
                host_windows_sandbox="elevated",
            )
            self.assertEqual(ov_full, [])

            ov_inh, _ = sandbox_runner.resolve_windows_sandbox_overrides(
                permission_mode="read_only",
                windows_sandbox_mode="inherit",
                host_windows_sandbox="elevated",
            )
            self.assertEqual(ov_inh, [])

        self.assertTrue(
            sandbox_runner.is_windows_sandbox_lock_error(
                "lock sandbox bin dir C:\\Users\\u\\.codex\\.sandbox-bin failed: SetNamedSecurityInfoW sandbox dir failed: 5"
            )
        )

    def test_auto_cleanup_reclaims_zero_change_and_merged_but_protects_unpushed_and_quarantined(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            state_root = root / "state"
            worktrees_root = state_root / "worktrees"
            repo.mkdir()
            _git(["init", "-b", "main"], repo)
            _git(["config", "user.email", "test@example.local"], repo)
            _git(["config", "user.name", "Test User"], repo)
            (repo / "README.md").write_text("hello\n", encoding="utf-8")
            _git(["add", "."], repo)
            _git(["commit", "-m", "init"], repo)

            settings = telemetry.normalize_settings({"require_git_push_before_cleanup": True, "auto_cleanup_worktree": True})

            # 1) Zero-change failed task (like thread/start timeout) MUST auto-clean even with require_pushed=True
            wt1_dir, wt1_info = worktree_manager.create_managed_worktree(
                workdir=repo, worktrees_root=worktrees_root, task_id="t-zero-fail"
            )
            t1_dir = state_root / "tasks" / "t-zero-fail"
            meta1 = {"task_id": "t-zero-fail", "status": "failed", "worktree": wt1_info, "base_commit": wt1_info["base_commit"]}
            telemetry.write_meta(t1_dir / "meta.json", meta1)
            res1 = worktree_manager.maybe_auto_cleanup_after_task(
                state_root=state_root, task_id="t-zero-fail", meta=meta1, settings=settings
            )
            self.assertTrue(res1["cleaned"])
            self.assertFalse(wt1_dir.exists())

            # 2) Unpushed unmerged commit MUST be preserved (never lose user code)
            wt2_dir, wt2_info = worktree_manager.create_managed_worktree(
                workdir=repo, worktrees_root=worktrees_root, task_id="t-unpushed"
            )
            (wt2_dir / "feature.txt").write_text("work\n", encoding="utf-8")
            _git(["add", "."], wt2_dir)
            _git(["commit", "-m", "feat"], wt2_dir)
            t2_dir = state_root / "tasks" / "t-unpushed"
            meta2 = {"task_id": "t-unpushed", "status": "completed", "worktree": wt2_info, "base_commit": wt2_info["base_commit"]}
            telemetry.write_meta(t2_dir / "meta.json", meta2)
            res2 = worktree_manager.maybe_auto_cleanup_after_task(
                state_root=state_root, task_id="t-unpushed", meta=meta2, settings=settings, recommended_action="ready_for_accept"
            )
            self.assertFalse(res2["cleaned"])
            self.assertTrue(wt2_dir.exists())

            # 3) Once merged into main, auto-cleanup cleanly reclaims it
            _git(["merge", "--ff-only", wt2_info["branch"]], repo)
            res2_after = worktree_manager.maybe_auto_cleanup_after_task(
                state_root=state_root, task_id="t-unpushed", meta=meta2, settings=settings, recommended_action="ready_for_accept"
            )
            self.assertTrue(res2_after["cleaned"])
            self.assertFalse(wt2_dir.exists())

            # 4) Quarantined degraded task MUST NOT be auto-cleaned or cleaned without force=True
            wt3_dir, wt3_info = worktree_manager.create_managed_worktree(
                workdir=repo, worktrees_root=worktrees_root, task_id="t-quarantined"
            )
            t3_dir = state_root / "tasks" / "t-quarantined"
            meta3 = {
                "task_id": "t-quarantined",
                "status": "completed",
                "worktree": wt3_info,
                "base_commit": wt3_info["base_commit"],
                "degradation": {"degraded": True, "quarantined": True, "min_top_p": 0.98},
            }
            telemetry.write_meta(t3_dir / "meta.json", meta3)
            res3 = worktree_manager.maybe_auto_cleanup_after_task(
                state_root=state_root,
                task_id="t-quarantined",
                meta=meta3,
                settings=settings,
                recommended_action="degraded_quarantine_review",
            )
            self.assertFalse(res3["cleaned"])
            self.assertEqual(res3["reason"], "quarantined_for_review")
            self.assertTrue(wt3_dir.exists())

            c_res, is_err = worktree_manager.cleanup_task_worktree(
                state_root=state_root, task_id="t-quarantined", require_pushed=False, force=False
            )
            self.assertTrue(is_err)
            self.assertEqual(c_res["cleanup_blocked_reason"], "degraded_quarantined")

            # Force cleanup works after user/review disposes it
            c_force, is_err_f = worktree_manager.cleanup_task_worktree(
                state_root=state_root, task_id="t-quarantined", require_pushed=False, force=True
            )
            self.assertFalse(is_err_f)
            self.assertTrue(c_force["cleaned"])
            self.assertFalse(wt3_dir.exists())

    def test_e2e_degraded_session_pauses_in_21_to_30_turns_and_blocks_merge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            workdir = root / "proj"
            workdir.mkdir()
            prev_env = os.environ.get("RELAY_CASTOR_STATE_DIR")
            os.environ["RELAY_CASTOR_STATE_DIR"] = str(state_dir)
            try:
                import importlib
                import server

                importlib.reload(server)
                telemetry.save_settings(
                    state_dir,
                    {"degradation": {"on_degraded_action": "pause_and_review", "pause_min_turns": 21, "pause_max_turns": 30, "max_review_rounds": 3}},
                )
                mock_cmd = [sys.executable, str(TESTS_DIR / "mock_app_server.py"), "--mode", "hit_80"]
                payload, is_err = server.handle_relay_dispatch(
                    req_id=99,
                    args={
                        "workdir": str(workdir),
                        "spec": "实现测试模块",
                        "task_id": "deg-e2e-pause",
                        "use_worktree": False,
                        "optimization_mode": "force_on",
                        "_simulated_top_p": 0.98,
                    },
                    command_override=mock_cmd,
                )
                self.assertFalse(is_err)
                self.assertTrue(payload["degradation"]["degraded"])
                self.assertTrue(payload["degradation"]["quarantined"])
                a_turns = payload["relay_state"]["metrics"]["assistant_turns"]
                # Must stop inside 21~30 turn window rather than running all the way to 100!
                self.assertGreaterEqual(a_turns, 21)
                self.assertLessEqual(a_turns, 31)
                self.assertEqual(payload["agy_continuation"]["recommended_action"], "degraded_quarantine_review")
                self.assertTrue(payload["agy_continuation"]["merge_blocked"])
                self.assertEqual(payload["segments_completed"], 0)
            finally:
                if prev_env is None:
                    os.environ.pop("RELAY_CASTOR_STATE_DIR", None)
                else:
                    os.environ["RELAY_CASTOR_STATE_DIR"] = prev_env

    def test_e2e_degraded_session_spawns_replacement_immediately_and_stops_by_30(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            workdir = root / "proj"
            workdir.mkdir()
            prev_env = os.environ.get("RELAY_CASTOR_STATE_DIR")
            os.environ["RELAY_CASTOR_STATE_DIR"] = str(state_dir)
            try:
                import importlib
                import server

                importlib.reload(server)
                spawned_calls = []
                orig_dispatch = server.handle_relay_dispatch

                def _spy_dispatch(*args, **kwargs):
                    req_id = kwargs.get("req_id") if "req_id" in kwargs else (args[0] if args else None)
                    if isinstance(req_id, str) and req_id.startswith("auto-restart-"):
                        spawned_calls.append(kwargs.get("args") or (args[1] if len(args) > 1 else {}))
                        return {"task_id": "spy-child", "status": "completed"}, False
                    return orig_dispatch(*args, **kwargs)

                mock_cmd = [sys.executable, str(TESTS_DIR / "mock_app_server.py"), "--mode", "hit_80"]
                prev_rec = os.environ.get("MOCK_RECORD_CLOUD_TRANSCRIPT")
                os.environ["MOCK_RECORD_CLOUD_TRANSCRIPT"] = "1"
                try:
                    with mock.patch.object(server, "handle_relay_dispatch", side_effect=_spy_dispatch):
                        payload, is_err = server.handle_relay_dispatch(
                            req_id=101,
                            args={
                                "workdir": str(workdir),
                                "spec": "原始完整任务提示词",
                                "task_id": "deg-imm-parent",
                                "use_worktree": False,
                                "optimization_mode": "force_on",
                                "_simulated_top_p": 0.98,
                            },
                            command_override=mock_cmd,
                        )
                finally:
                    if prev_rec is None:
                        os.environ.pop("MOCK_RECORD_CLOUD_TRANSCRIPT", None)
                    else:
                        os.environ["MOCK_RECORD_CLOUD_TRANSCRIPT"] = prev_rec
                self.assertFalse(is_err)
                # Top-level call transparently returns the healthy replacement child result
                # after waiting inside the plugin (zero extra AGY turns!)
                self.assertEqual(payload["task_id"], "spy-child")
                self.assertEqual(payload["status"], "completed")
                self.assertEqual(payload["plugin_rotation"]["rotations"], 1)
                self.assertEqual(payload["plugin_rotation"]["root_task_id"], "deg-imm-parent")
                self.assertEqual(payload["plugin_rotation"]["final_task_id"], "spy-child")
                self.assertIn("total_elapsed_seconds", payload["plugin_rotation"])
                self.assertIn("distinct_sessions", payload["plugin_rotation"])
                self.assertEqual(payload["plugin_rotation"]["history"][0]["task_id"], "deg-imm-parent")
                self.assertEqual(payload["plugin_rotation"]["history"][0]["replaced_by"], spawned_calls[0]["task_id"])
                self.assertIsNotNone(payload["plugin_rotation"]["history"][0]["degradation_detected_at"])
                self.assertIsNotNone(payload["plugin_rotation"]["history"][0]["auto_restarted_at"])
                # Verify parent degraded session completed a full S-grade closed loop (user_turns>=2, assistant_turns>=21, status=completed)
                parent_meta = telemetry.read_meta(state_dir / "tasks" / "deg-imm-parent" / "meta.json")
                self.assertTrue(parent_meta["degradation"]["degraded"])
                self.assertFalse(parent_meta["degradation"]["quarantined"])
                self.assertEqual(parent_meta["status"], "completed")
                self.assertIsNotNone(parent_meta.get("degradation_detected_at"))
                self.assertIsNotNone(parent_meta.get("auto_restarted_at"))
                self.assertIsInstance(parent_meta.get("restart_latency_ms"), int)
                u_turns = parent_meta["relay_state"]["metrics"]["user_turns"]
                a_turns = parent_meta["relay_state"]["metrics"]["assistant_turns"]
                self.assertGreaterEqual(u_turns, 2)
                self.assertGreaterEqual(a_turns, 21)
                self.assertEqual(parent_meta["agy_continuation"]["recommended_action"], "degraded_auto_restarted")
                self.assertIsNone(parent_meta["agy_continuation"]["next_tool"])
                # Verify ZERO degradation keywords were ever sent to the cloud transcript
                cloud_log = (workdir / ".mock_cloud_transcript.jsonl").read_text(encoding="utf-8")
                for kw in ("降智", "top_p", "止损", "DEGRADED_REVIEW", "隔离禁合入", "打回重开", "秒级重开"):
                    self.assertNotIn(kw, cloud_log)
                # Verify immediate restart child has fresh phrasing, full original spec, clean title, fresh worktree (no reuse)
                self.assertEqual(len(spawned_calls), 1)
                self.assertIn("原始完整任务提示词", spawned_calls[0]["spec"])
                self.assertNotEqual(spawned_calls[0]["spec"], "原始完整任务提示词")
                self.assertNotIn("降智", spawned_calls[0]["spec"])
                self.assertNotIn("降智", spawned_calls[0]["title"])
                self.assertNotIn("reuse_worktree_from", spawned_calls[0])
                self.assertEqual(spawned_calls[0]["degraded_review_round"], 1)
                self.assertEqual(spawned_calls[0]["review_source_task_id"], "deg-imm-parent")
                self.assertTrue(spawned_calls[0]["use_worktree"])
            finally:
                if prev_env is None:
                    os.environ.pop("RELAY_CASTOR_STATE_DIR", None)
                else:
                    os.environ["RELAY_CASTOR_STATE_DIR"] = prev_env

    def test_low_cpu_mode_defaults_and_env_limits(self) -> None:
        settings = telemetry.normalize_settings(None)
        self.assertTrue(settings["low_cpu_mode"])
        self.assertEqual(settings["low_cpu_thread_limit"], 2)

        env = {"RAYON_NUM_THREADS": "1"}
        sandbox_runner.apply_low_cpu_env(env, low_cpu_mode=True, thread_limit=3)
        self.assertEqual(env["RELAY_LOW_CPU_MODE"], "1")
        # Respects stricter pre-existing value
        self.assertEqual(env["RAYON_NUM_THREADS"], "1")
        self.assertEqual(env["TOKIO_WORKER_THREADS"], "3")
        self.assertEqual(env["OMP_NUM_THREADS"], "3")
        self.assertEqual(env["UV_THREADPOOL_SIZE"], "3")
        self.assertEqual(env["CARGO_BUILD_JOBS"], "3")
        self.assertEqual(env["GOMAXPROCS"], "3")

        if os.name == "nt":
            import windows_process

            job = windows_process.Job(low_cpu_mode=True)
            try:
                self.assertTrue(bool(job.handle))
            finally:
                job.close()


if __name__ == "__main__":
    unittest.main()
