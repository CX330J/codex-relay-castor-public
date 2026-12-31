"""Integration tests for worktree creation, configurable git-push gate, and compact cleanup."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "mcp"))

import telemetry
from worktree_manager import (
    cleanup_stale_worktrees,
    cleanup_task_worktree,
    create_managed_worktree,
    inspect_worktrees,
    run_git,
)


class TestWorktreeManager(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.state_root = self.base / "state"
        self.remote_repo = self.base / "remote.git"
        self.local_repo = self.base / "local_repo"
        self.remote_repo.mkdir()
        self.local_repo.mkdir()

        assert run_git(["init", "--bare"], self.remote_repo)[0] == 0
        assert run_git(["init"], self.local_repo)[0] == 0
        assert run_git(["config", "user.email", "test@example.com"], self.local_repo)[0] == 0
        assert run_git(["config", "user.name", "Test User"], self.local_repo)[0] == 0
        (self.local_repo / "README.md").write_text("init\n", encoding="utf-8")
        assert run_git(["add", "README.md"], self.local_repo)[0] == 0
        assert run_git(["commit", "-m", "initial"], self.local_repo)[0] == 0
        assert run_git(["remote", "add", "origin", str(self.remote_repo)], self.local_repo)[0] == 0
        assert run_git(["push", "-u", "origin", "HEAD"], self.local_repo)[0] == 0

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed_task(self, task_id: str) -> tuple[Path, Path, dict]:
        eff_dir, wt_info = create_managed_worktree(
            workdir=self.local_repo,
            worktrees_root=self.state_root / "worktrees",
            task_id=task_id,
        )
        (eff_dir / f"{task_id}.txt").write_text("x" * 2048, encoding="utf-8")
        assert run_git(["add", "."], eff_dir)[0] == 0
        assert run_git(["commit", "-m", f"feat {task_id}"], eff_dir)[0] == 0

        tdir = self.state_root / "tasks" / task_id
        tdir.mkdir(parents=True, exist_ok=True)
        (tdir / "events-r1.jsonl").write_text("{\"e\":1}\n" * 5000, encoding="utf-8")
        (tdir / "stderr-r1.log").write_text("warn\n" * 2000, encoding="utf-8")
        meta = {
            "task_id": task_id,
            "title": task_id,
            "status": "completed",
            "worktree": wt_info,
            "updated_at": telemetry.utc_now(),
        }
        telemetry.write_meta(tdir / "meta.json", meta)
        return eff_dir, tdir, wt_info

    def test_push_gate_blocks_unpushed_and_allows_when_pushed_or_disabled(self) -> None:
        eff1, tdir1, wt1 = self._seed_task("wt-push-gate")

        snap = inspect_worktrees(self.state_root)
        self.assertEqual(snap["active_worktrees"], 1)
        self.assertFalse(snap["items"][0]["push_status"]["is_pushed_to_remote"])

        # Push gate ON -> blocked
        res_blocked, is_err = cleanup_task_worktree(
            state_root=self.state_root,
            task_id="wt-push-gate",
            delete_branch=True,
            clean_logs="compact",
            require_pushed=True,
        )
        self.assertTrue(is_err)
        self.assertEqual(res_blocked["cleanup_blocked_reason"], "unpushed_commits")
        self.assertTrue(eff1.exists())

        # Push branch to remote -> now compact cleanup succeeds, deletes big wt & logs, keeps meta.json!
        rc, _, err = run_git(["push", "-u", "origin", wt1["branch"]], eff1)
        self.assertEqual(rc, 0, err)

        res_ok, is_err2 = cleanup_task_worktree(
            state_root=self.state_root,
            task_id="wt-push-gate",
            delete_branch=True,
            clean_logs="compact",
            require_pushed=True,
        )
        self.assertFalse(is_err2)
        self.assertTrue(res_ok["cleaned"])
        self.assertTrue(res_ok["branch_deleted"])
        self.assertFalse(eff1.exists())
        self.assertFalse((tdir1 / "events-r1.jsonl").exists())
        self.assertFalse((tdir1 / "stderr-r1.log").exists())
        self.assertTrue((tdir1 / "meta.json").is_file())
        self.assertTrue((self.state_root / "telemetry.jsonl").is_file())

        # Second task: push gate OFF -> allows direct local cleanup without pushing
        eff2, tdir2, _ = self._seed_task("wt-no-push-gate")
        res_direct, err_direct = cleanup_task_worktree(
            state_root=self.state_root,
            task_id="wt-no-push-gate",
            delete_branch=True,
            clean_logs="compact",
            require_pushed=False,
        )
        self.assertFalse(err_direct)
        self.assertTrue(res_direct["cleaned"])
        self.assertFalse(eff2.exists())
        self.assertTrue((tdir2 / "meta.json").is_file())

    def test_cleanup_stale_dry_run_and_execute(self) -> None:
        eff, _, wt = self._seed_task("wt-stale-1")
        assert run_git(["push", "-u", "origin", wt["branch"]], eff)[0] == 0

        preview = cleanup_stale_worktrees(state_root=self.state_root, dry_run=True, require_pushed=True)
        self.assertEqual(preview["candidate_count"], 1)
        self.assertTrue(eff.exists())

        applied = cleanup_stale_worktrees(state_root=self.state_root, dry_run=False, require_pushed=True)
        self.assertEqual(len(applied["cleaned"]), 1)
        self.assertFalse(eff.exists())

    def test_cleanup_expired_codex_rollouts_respects_retention_and_active_sessions(self) -> None:
        import os
        import time
        from worktree_manager import cleanup_expired_codex_rollouts

        sessions = self.base / "codex_sessions"
        old_day = sessions / "2026" / "12" / "20"
        new_day = sessions / "2026" / "12" / "28"
        old_day.mkdir(parents=True)
        new_day.mkdir(parents=True)

        now = time.time()
        expired_file = old_day / "rollout-old-session.jsonl"
        protected_file = old_day / "rollout-active-sid-999.jsonl"
        recent_file = new_day / "rollout-new-session.jsonl"
        expired_file.write_text('{"type":"test"}\n' * 100, encoding="utf-8")
        protected_file.write_text('{"type":"active"}\n' * 50, encoding="utf-8")
        recent_file.write_text('{"type":"recent"}\n' * 50, encoding="utf-8")

        five_days_ago = now - (5 * 86400)
        os.utime(expired_file, (five_days_ago, five_days_ago))
        os.utime(protected_file, (five_days_ago, five_days_ago))
        os.utime(recent_file, (now - 3600, now - 3600))

        preview = cleanup_expired_codex_rollouts(
            retention_days=3,
            protected_session_ids={"active-sid-999"},
            dry_run=True,
            sessions_root=sessions,
            now_ts=now,
        )
        self.assertEqual(preview["candidate_files"], 1)
        self.assertEqual(preview["deleted_files"], 0)
        self.assertEqual(preview["skipped_protected"], 1)
        self.assertTrue(expired_file.is_file())

        done = cleanup_expired_codex_rollouts(
            retention_days=3,
            protected_session_ids={"active-sid-999"},
            dry_run=False,
            sessions_root=sessions,
            now_ts=now,
        )
        self.assertEqual(done["deleted_files"], 1)
        self.assertEqual(done["skipped_protected"], 1)
        self.assertEqual(done["errors"], 0)
        self.assertFalse(expired_file.exists())
        self.assertTrue(protected_file.is_file())
        self.assertTrue(recent_file.is_file())


if __name__ == "__main__":
    unittest.main()
