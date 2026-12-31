"""Native Git worktree inspection, configurable git-push gate, and compact cleanup manager."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from castor_platform import WINDOWS, build_env, codex_home_dir, executable_path
from telemetry import read_meta, state_transaction, upsert_task_record, utc_now, write_meta

HEAVY_LOG_PREFIXES = ("events-", "stderr-")
HEAVY_LOG_SUFFIXES = (".jsonl", ".log")


def run_git(args: List[str], cwd: Path, timeout: int = 30) -> Tuple[int, str, str]:
    try:
        git_bin = executable_path("git.exe") if WINDOWS else "git"
        if not git_bin:
            return 1, "", "未在 PATH 中找到 git"
        proc = subprocess.run(
            [git_bin, *args],
            cwd=str(cwd),
            env=build_env(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except Exception as exc:
        return 1, "", str(exc)


def detect_git_root(workdir: Path) -> Optional[Path]:
    rc, out, _ = run_git(["rev-parse", "--show-toplevel"], workdir)
    if rc == 0 and out:
        return Path(out).resolve()
    return None


def resolve_git_diff_base(root: Path) -> Optional[str]:
    rc, commit, _ = run_git(["rev-parse", "--verify", "HEAD"], root)
    if rc == 0 and commit:
        return commit
    rc, _, _ = run_git(["symbolic-ref", "--quiet", "HEAD"], root)
    if rc != 0:
        return None
    rc, empty_tree, _ = run_git(["hash-object", "-t", "tree", "--stdin"], root)
    return empty_tree if rc == 0 and empty_tree else None


def collect_git_summary(workdir: Path, base_commit: Optional[str] = None) -> Dict[str, Any]:
    git_root = detect_git_root(workdir)
    if git_root is None:
        return {"is_git_repo": False}

    _, branch, _ = run_git(["rev-parse", "--abbrev-ref", "HEAD"], workdir)
    _, head, _ = run_git(["rev-parse", "--short", "HEAD"], workdir)
    _, status_short, _ = run_git(["status", "--short"], workdir)
    diff_ref = base_commit or "HEAD"
    rc, diff_stat, _ = run_git(["diff", "--stat", diff_ref], workdir)
    if rc != 0:
        diff_stat = ""

    def _clip(text: str, max_lines: int = 40) -> str:
        lines = [ln for ln in text.splitlines() if ln.strip()]
        if len(lines) <= max_lines:
            return "\n".join(lines)
        return "\n".join(lines[:max_lines]) + f"\n... (其余 {len(lines) - max_lines} 行省略)"

    return {
        "is_git_repo": True,
        "branch": branch,
        "head": head,
        "dirty": bool(status_short.strip()),
        "diff_stat": _clip(diff_stat),
        "status_short": _clip(status_short),
    }


def create_managed_worktree(
    *,
    workdir: Path,
    worktrees_root: Path,
    task_id: str,
    base_ref: str = "HEAD",
) -> Tuple[Path, Dict[str, Any]]:
    repo_root = detect_git_root(workdir)
    if repo_root is None:
        raise ValueError(f"启用 use_worktree=true 需要 Git 仓库，但 {workdir} 不在 Git 仓库中。")
    rc, base_commit, err = run_git(["rev-parse", "--verify", base_ref], repo_root)
    if rc != 0 or not base_commit:
        raise ValueError(f"无法解析 base_ref '{base_ref}': {err}")

    rel_subdir = os.path.relpath(workdir, repo_root)
    wt_path = worktrees_root / task_id
    branch_name = f"relay/{task_id}"
    worktrees_root.mkdir(parents=True, exist_ok=True)
    rc, _, err = run_git(["worktree", "add", "-b", branch_name, str(wt_path), base_commit], repo_root, timeout=60)
    if rc != 0:
        raise ValueError(f"git worktree add 失败：{err}")

    effective_workdir = wt_path if rel_subdir == "." else (wt_path / rel_subdir)
    return effective_workdir, {
        "enabled": True,
        "repo_root": str(repo_root),
        "path": str(wt_path),
        "branch": branch_name,
        "base_commit": base_commit,
    }


def dir_size_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    if path.is_file():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    total = 0
    for root, _, files in os.walk(path):
        for fname in files:
            try:
                total += (Path(root) / fname).stat().st_size
            except OSError:
                pass
    return total


def check_remote_push_status(
    repo_root: Path,
    branch: Optional[str],
    wt_path: Optional[Path] = None,
    base_commit: Optional[str] = None,
    *,
    allow_network_ls_remote: bool = True,
) -> Dict[str, Any]:
    """Verify whether the branch HEAD commit has been pushed to any remote, merged into main, or has zero changes."""
    probe_dir = wt_path if (wt_path and wt_path.is_dir()) else repo_root
    target_ref = branch or "HEAD"
    rc_head, head_sha, _ = run_git(["rev-parse", "--verify", target_ref], probe_dir)
    if rc_head != 0 or not head_sha:
        return {
            "head_sha": None,
            "has_remote": False,
            "is_pushed_to_remote": False,
            "is_merged_into_main": False,
            "zero_changes": False,
            "remote_branches_containing": [],
            "unpushed_commits": None,
            "dirty": False,
        }

    dirty = False
    if wt_path and wt_path.is_dir():
        _, st, _ = run_git(["status", "--short"], wt_path)
        dirty = bool(st.strip())

    # Zero-change detection: HEAD equals base_commit (no new commits) AND working tree is completely clean
    zero_changes = False
    if base_commit and not dirty:
        rc_base, base_full, _ = run_git(["rev-parse", "--verify", base_commit], repo_root)
        if rc_base == 0 and base_full and head_sha == base_full:
            zero_changes = True

    # Merged-into-main detection: check if head_sha is an ancestor of local main/master or repo HEAD
    is_merged_into_main = False
    if not dirty:
        for main_ref in ("main", "master", "HEAD"):
            rc_m, m_sha, _ = run_git(["rev-parse", "--verify", main_ref], repo_root)
            if rc_m == 0 and m_sha:
                rc_anc, _, _ = run_git(["merge-base", "--is-ancestor", head_sha, m_sha], repo_root)
                if rc_anc == 0:
                    # Only count as merged if main_ref is not the worktree's own branch
                    if main_ref != branch:
                        is_merged_into_main = True
                        break

    rc_rem, remotes_out, _ = run_git(["remote"], repo_root)
    remotes = [r.strip() for r in remotes_out.splitlines() if r.strip()] if rc_rem == 0 else []
    has_remote = bool(remotes)

    # Check remote-tracking refs locally first
    rc_contains, contains_out, _ = run_git(["branch", "-r", "--contains", head_sha], repo_root)
    remote_branches = [ln.strip() for ln in contains_out.splitlines() if ln.strip()] if rc_contains == 0 else []
    is_pushed = bool(remote_branches)

    # Also check ls-remote directly if not yet in local remote-tracking refs (skip slow network check when disabled, zero_changes, or already merged)
    if allow_network_ls_remote and not is_pushed and not zero_changes and not is_merged_into_main and has_remote and branch:
        remote_name = "origin" if "origin" in remotes else remotes[0]
        rc_ls, ls_out, _ = run_git(["ls-remote", "--heads", remote_name, branch], repo_root, timeout=5)
        if rc_ls == 0 and ls_out:
            for line in ls_out.splitlines():
                parts = line.split()
                if parts and parts[0] == head_sha:
                    is_pushed = True
                    remote_branches.append(f"{remote_name}/{branch}")
                    break

    unpushed_commits: Optional[int] = None
    if is_pushed or zero_changes:
        unpushed_commits = 0
    elif has_remote and branch:
        rc_cnt, cnt_out, _ = run_git(["rev-list", "--count", f"@{{u}}..{branch}"], probe_dir)
        if rc_cnt == 0 and cnt_out.isdigit():
            unpushed_commits = int(cnt_out)
        else:
            rc_all, all_out, _ = run_git(["rev-list", "--count", branch, "--not", "--remotes"], repo_root)
            if rc_all == 0 and all_out.isdigit():
                unpushed_commits = int(all_out)

    return {
        "head_sha": head_sha[:12],
        "has_remote": has_remote,
        "is_pushed_to_remote": is_pushed,
        "is_merged_into_main": is_merged_into_main,
        "zero_changes": zero_changes,
        "remote_branches_containing": remote_branches[:5],
        "unpushed_commits": unpushed_commits,
        "dirty": dirty,
    }


def _task_log_sizes(task_dir: Path) -> Tuple[int, int]:
    heavy = 0
    light = 0
    if not task_dir.is_dir():
        return 0, 0
    for item in task_dir.iterdir():
        if not item.is_file():
            continue
        try:
            sz = item.stat().st_size
        except OSError:
            continue
        if item.name.startswith(HEAVY_LOG_PREFIXES) or item.suffix.lower() in HEAVY_LOG_SUFFIXES:
            heavy += sz
        else:
            light += sz
    return heavy, light


def inspect_worktrees(
    state_root: Path,
    task_id: Optional[str] = None,
    *,
    extra_roots: Optional[List[Path]] = None,
    max_items: int = 40,
    fast_mode: bool = False,
) -> Dict[str, Any]:
    """Native inspection of managed worktrees across primary + legacy roots, with push/merge/quarantine status.

    When `fast_mode=True` (used by live-refreshing Monitor UI), skips slow recursive `os.walk`
    directory sizing and skips network `git ls-remote` calls so responses stay sub-second even
    when hundreds of historical worktrees exist.
    """
    roots = [state_root]
    for er in extra_roots or []:
        if er and er != state_root and er not in roots:
            roots.append(er)

    entries: List[Tuple[Path, Path, Dict[str, Any]]] = []
    seen_ids: set[str] = set()
    scan_cap = max(max_items * 4, 250) if not task_id else 10
    for root in roots:
        tasks_root = root / "tasks"
        if not tasks_root.is_dir():
            continue
        if task_id:
            dirs = [tasks_root / task_id]
        else:
            try:
                dirs = sorted(tasks_root.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)[:scan_cap]
            except OSError:
                continue
        for task_dir in dirs:
            if not task_dir.is_dir():
                continue
            meta = read_meta(task_dir / "meta.json")
            if not meta:
                continue
            tid = str(meta.get("task_id") or task_dir.name)
            norm_tid = os.path.normcase(tid)
            if norm_tid in seen_ids:
                continue
            seen_ids.add(norm_tid)
            entries.append((root, task_dir, meta))

    entries.sort(key=lambda x: str(x[2].get("updated_at") or ""), reverse=True)

    # Fast count of active worktree directories directly on disk (O(1) per dir, no os.walk / no git)
    active_wt_dirs_count = 0
    for root in roots:
        wroot = root / "worktrees"
        if wroot.is_dir():
            try:
                active_wt_dirs_count += sum(1 for p in wroot.iterdir() if p.is_dir())
            except OSError:
                pass

    items: List[Dict[str, Any]] = []
    total_wt_bytes = 0
    total_heavy_bytes = 0
    git_checked_count = 0
    git_check_budget = 12 if fast_mode else max_items

    for root, task_dir, meta in entries:
        if not task_id and len(items) >= max_items:
            break
        wt = meta.get("worktree") or {}
        wt_enabled = bool(wt.get("enabled"))
        wt_path = Path(wt["path"]) if wt.get("path") else None
        wt_exists = bool(wt_path and wt_path.exists())

        heavy_b, light_b = _task_log_sizes(task_dir)
        total_heavy_bytes += heavy_b

        repo_root = Path(wt["repo_root"]) if wt.get("repo_root") else None
        branch = wt.get("branch")
        base_commit = wt.get("base_commit") or meta.get("base_commit")
        wt_bytes = 0 if fast_mode else (dir_size_bytes(wt_path) if wt_exists and wt_path else 0)
        total_wt_bytes += wt_bytes

        push_info: Dict[str, Any] = {}
        if wt_enabled and wt_exists and repo_root and repo_root.is_dir() and git_checked_count < git_check_budget:
            git_checked_count += 1
            push_info = check_remote_push_status(
                repo_root,
                branch,
                wt_path if wt_exists else None,
                base_commit=base_commit,
                allow_network_ls_remote=False,
            )

        metrics = ((meta.get("relay_state") or {}).get("metrics")) or {}
        deg = meta.get("degradation") or {}
        items.append(
            {
                "task_id": meta.get("task_id", task_dir.name),
                "title": meta.get("title") or task_dir.name,
                "status": meta.get("status"),
                "state_root": str(root),
                "chain_id": meta.get("chain_id"),
                "chain_segment": meta.get("chain_segment", 1),
                "worktree_enabled": wt_enabled,
                "worktree_exists": wt_exists,
                "worktree_path": str(wt_path) if wt_path else None,
                "branch": branch,
                "cleaned_at": wt.get("cleaned_at"),
                "quarantined": bool(deg.get("quarantined")),
                "degraded": bool(deg.get("degraded")),
                "min_top_p": deg.get("min_top_p"),
                "push_status": push_info,
                "worktree_size_mb": round(wt_bytes / (1024 * 1024), 2),
                "heavy_logs_size_mb": round(heavy_b / (1024 * 1024), 2),
                "light_meta_size_kb": round(light_b / 1024, 1),
                "user_turns": metrics.get("user_turns", 0),
                "assistant_turns": metrics.get("assistant_turns", 0),
                "context_input_tokens": metrics.get("context_input_tokens", 0),
                "updated_at": meta.get("updated_at"),
            }
        )

    return {
        "total_tasks": len(entries),
        "shown_items": len(items),
        "active_worktrees": active_wt_dirs_count or sum(1 for i in items if i["worktree_exists"]),
        "total_worktree_size_mb": round(total_wt_bytes / (1024 * 1024), 2),
        "total_heavy_logs_size_mb": round(total_heavy_bytes / (1024 * 1024), 2),
        "fast_mode": fast_mode,
        "items": items,
    }


def _force_rmtree_windows_safe(target: Path, retries: int = 3) -> bool:
    """Robustly delete a worktree directory on Windows (clears read-only flags & retries brief handle locks)."""
    import stat as _stat

    def _on_rm_error(func: Any, path_str: str, _exc_info: Any) -> None:
        try:
            os.chmod(path_str, _stat.S_IWRITE | _stat.S_IREAD)
            func(path_str)
        except OSError:
            pass

    for attempt in range(max(1, retries)):
        if not target.exists():
            return True
        shutil.rmtree(target, onerror=_on_rm_error)
        if not target.exists():
            return True
        time.sleep(0.2 * (attempt + 1))
    return not target.exists()


def _clean_task_logs(task_dir: Path, clean_logs: str) -> Tuple[List[str], int]:
    """Delete heavy logs (compact) or entire task dir (all), returning messages and bytes freed."""
    removed_bytes = 0
    messages: List[str] = []
    if clean_logs == "none" or not task_dir.is_dir():
        return messages, 0

    if clean_logs == "all":
        removed_bytes = dir_size_bytes(task_dir)
        shutil.rmtree(task_dir, ignore_errors=True)
        messages.append(f"已彻底删除任务目录 {task_dir.name}（释放 {round(removed_bytes / (1024 * 1024), 2)} MB）")
        return messages, removed_bytes

    # Default 'compact': remove heavy events-*.jsonl, stderr-*.log, intermediate feedback prompts;
    # keep lightweight meta.json and final report for auditability.
    deleted_files = 0
    for item in list(task_dir.iterdir()):
        if not item.is_file():
            continue
        is_heavy = (
            item.name.startswith(HEAVY_LOG_PREFIXES)
            or item.suffix.lower() in HEAVY_LOG_SUFFIXES
            or item.name.startswith("feedback-r")
        )
        if is_heavy:
            try:
                removed_bytes += item.stat().st_size
                item.unlink(missing_ok=True)
                deleted_files += 1
            except OSError:
                pass
    if deleted_files > 0:
        messages.append(
            f"已按 compact 模式清理 {deleted_files} 个过程大日志文件（释放 {round(removed_bytes / (1024 * 1024), 2)} MB），保留轻量 meta.json 与遥测汇总。"
        )
    return messages, removed_bytes


def cleanup_task_worktree(
    *,
    state_root: Path,
    task_id: str,
    delete_branch: bool = True,
    clean_logs: str = "compact",
    require_pushed: bool = True,
    allow_zero_change: bool = True,
    allow_merged_to_main: bool = True,
    allow_network_ls_remote: bool = True,
    force: bool = False,
    extra_roots: Optional[List[Path]] = None,
) -> Tuple[Dict[str, Any], bool]:
    """Safely remove managed worktree, optional branch, and heavy logs with configurable push/zero-change/merge/quarantine gates."""
    target_root = state_root
    task_dir = state_root / "tasks" / task_id
    meta_path = task_dir / "meta.json"
    meta = read_meta(meta_path)
    if not meta and extra_roots:
        for alt in extra_roots:
            cand_dir = alt / "tasks" / task_id
            cand_meta = read_meta(cand_dir / "meta.json")
            if cand_meta:
                target_root = alt
                task_dir = cand_dir
                meta_path = cand_dir / "meta.json"
                meta = cand_meta
                break
    if not meta:
        return {"task_id": task_id, "cleaned": False, "error": f"未找到任务：{task_id}"}, True

    wt = dict(meta.get("worktree") or {})
    deg = meta.get("degradation") or {}
    messages: List[str] = []
    freed_bytes = 0
    branch_deleted = False

    if wt.get("enabled"):
        repo_root = Path(wt["repo_root"])
        wt_path = Path(wt["path"])
        branch = wt.get("branch")
        base_commit = wt.get("base_commit") or meta.get("base_commit")

        if not force and deg.get("quarantined"):
            return (
                {
                    "task_id": task_id,
                    "cleaned": False,
                    "cleanup_blocked_reason": "degraded_quarantined",
                    "error": "该任务因检测到疑似降智已被隔离保留（禁止直接合入主线，等待二轮审核/校验）。确认废弃或复核完成后请传 force=true 清理。",
                },
                True,
            )

        push_status = check_remote_push_status(
            repo_root,
            branch,
            wt_path if wt_path.exists() else None,
            base_commit=base_commit,
            allow_network_ls_remote=allow_network_ls_remote,
        )
        if not force and push_status.get("dirty"):
            return (
                {
                    "task_id": task_id,
                    "cleaned": False,
                    "cleanup_blocked_reason": "uncommitted_changes",
                    "push_status": push_status,
                    "error": "工作树中存在未提交改动，已阻止清理。请先提交或合并改动，或显式传 force=true 强制放弃。",
                },
                True,
            )

        safe_by_zero_change = bool(allow_zero_change and push_status.get("zero_changes"))
        safe_by_merged = bool(allow_merged_to_main and push_status.get("is_merged_into_main"))
        safe_by_pushed = bool(push_status.get("is_pushed_to_remote"))

        if require_pushed and not force and not (safe_by_pushed or safe_by_zero_change or safe_by_merged):
            return (
                {
                    "task_id": task_id,
                    "cleaned": False,
                    "cleanup_blocked_reason": "unpushed_commits",
                    "push_status": push_status,
                    "error": (
                        "当前已开启「清理前校验 git push」开关，但检测到该分支存在尚未推送到远端且未合入主线的新提交。"
                        "请先 git push 或合入主线后再清理，或在设置/参数中关闭 require_pushed。"
                    ),
                },
                True,
            )

        if wt_path.exists():
            wt_bytes = dir_size_bytes(wt_path)
            git_args = ["worktree", "remove"]
            if force:
                git_args.append("--force")
            git_args.append(str(wt_path))
            rc, out, err = run_git(git_args, repo_root, timeout=60)
            if rc != 0 and (force or safe_by_zero_change or safe_by_merged or safe_by_pushed):
                # Fallback for Windows read-only files / brief handle locks inside .ohpm or node_modules
                if _force_rmtree_windows_safe(wt_path):
                    run_git(["worktree", "prune"], repo_root)
                    rc = 0
            if rc != 0:
                return (
                    {
                        "task_id": task_id,
                        "cleaned": False,
                        "error": f"git worktree remove 失败：{err or out}",
                    },
                    True,
                )
            freed_bytes += wt_bytes
            reason_tag = "0改动安全回收" if safe_by_zero_change else ("已合入安全回收" if safe_by_merged else "已推送/显式清理")
            messages.append(f"已移除工作树目录 {wt_path}（{reason_tag}，释放 {round(wt_bytes / (1024 * 1024), 2)} MB）")
        else:
            run_git(["worktree", "prune"], repo_root)
            messages.append("工作树目录已不存在，已执行 git worktree prune 清理残留元数据。")

        if delete_branch and branch:
            rc, out, err = run_git(["branch", "-d", branch], repo_root)
            if rc != 0 and (force or safe_by_pushed or safe_by_zero_change or safe_by_merged):
                rc, out, err = run_git(["branch", "-D", branch], repo_root)
            if rc == 0:
                branch_deleted = True
                messages.append(f"已删除本地分支 `{branch}`")
            else:
                messages.append(f"本地分支 `{branch}` 未删除：{err or out}")

        run_git(["worktree", "prune"], repo_root)
        wt["cleaned_at"] = utc_now()
    else:
        messages.append("该任务未使用受管工作树，仅执行过程日志清理。")

    log_msgs, log_bytes = _clean_task_logs(task_dir, clean_logs)
    messages.extend(log_msgs)
    freed_bytes += log_bytes

    if clean_logs != "all" and meta_path.parent.is_dir():
        with state_transaction(target_root):
            latest = read_meta(meta_path) or meta
            latest["worktree"] = wt
            latest["logs_cleaned_mode"] = clean_logs
            latest["updated_at"] = utc_now()
            write_meta(meta_path, latest)
        upsert_task_record(target_root, latest)

    return (
        {
            "task_id": task_id,
            "cleaned": True,
            "state_root": str(target_root),
            "clean_logs_mode": clean_logs,
            "require_pushed": require_pushed,
            "branch_deleted": branch_deleted,
            "freed_size_mb": round(freed_bytes / (1024 * 1024), 2),
            "messages": messages,
        },
        False,
    )


def maybe_auto_cleanup_after_task(
    *,
    state_root: Path,
    task_id: str,
    meta: Dict[str, Any],
    settings: Dict[str, Any],
    recommended_action: Optional[str] = None,
) -> Dict[str, Any]:
    """Automatically reclaim safe finished/failed worktrees without risking unmerged user code.

    Automatically cleans when:
    - Task is NOT quarantined for degradation review;
    - Task is NOT waiting for same-worktree handoff/resume (`handoff_new_session`, `resume_same_session`, `retry_after_429`);
    - Worktree is completely clean AND (zero new commits OR pushed to remote OR merged into main OR require_pushed=False).
    """
    if not settings.get("auto_cleanup_worktree", True):
        return {"attempted": False, "cleaned": False, "reason": "auto_cleanup_disabled"}

    status = str(meta.get("status") or "")
    clean_logs_mode = str(settings.get("default_clean_logs", "compact"))
    preserve_for_resume = recommended_action in (
        "resume_same_session",
        "retry_after_429",
        "degraded_quarantine_review",
        "degraded_review_limit_reached",
    )

    def _auto_compact_logs_only(base_reason: str, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Always reclaim heavy events-*.jsonl / stderr-*.log for finished tasks even when worktree is kept."""
        freed_log_mb = 0.0
        if (
            clean_logs_mode == "compact"
            and status in ("completed", "failed", "cancelled")
            and not preserve_for_resume
            and not (meta.get("degradation") or {}).get("quarantined")
        ):
            t_dir = state_root / "tasks" / task_id
            _, freed_b = _clean_task_logs(t_dir, "compact")
            freed_log_mb = round(freed_b / (1024 * 1024), 2)
        out: Dict[str, Any] = {
            "attempted": False,
            "cleaned": False,
            "reason": base_reason,
            "freed_logs_mb": freed_log_mb,
        }
        if extra:
            out.update(extra)
        return out

    wt = meta.get("worktree") or {}
    if not wt.get("enabled") or not wt.get("path") or not Path(wt["path"]).exists():
        return _auto_compact_logs_only("no_active_worktree")

    if recommended_action in ("degraded_reject_and_restart", "degraded_auto_restarted", "degraded_retry_limit_reached"):
        res, is_err = cleanup_task_worktree(
            state_root=state_root,
            task_id=task_id,
            delete_branch=True,
            clean_logs=str(settings.get("default_clean_logs", "compact")),
            require_pushed=False,
            allow_zero_change=True,
            allow_merged_to_main=True,
            force=True,
        )
        return {
            "attempted": True,
            "cleaned": not is_err and bool(res.get("cleaned")),
            "reason": "degraded_rejected_auto_reclaim" if not is_err else (res.get("error") or "degraded_cleanup_failed"),
            "freed_size_mb": res.get("freed_size_mb", 0.0),
            "branch_deleted": res.get("branch_deleted", False),
        }

    if (meta.get("degradation") or {}).get("quarantined"):
        return {"attempted": False, "cleaned": False, "reason": "quarantined_for_review"}

    # Never remove worktree if AGY is instructed to resume, handoff, or quarantine-review into this exact worktree
    if status == "completed" and recommended_action in (
        "handoff_new_session",
        "resume_same_session",
        "retry_after_429",
        "degraded_quarantine_review",
        "degraded_review_limit_reached",
    ):
        return _auto_compact_logs_only(f"preserved_for_{recommended_action}")

    repo_root = Path(wt["repo_root"])
    wt_path = Path(wt["path"])
    branch = wt.get("branch")
    base_commit = wt.get("base_commit") or meta.get("base_commit")
    if not repo_root.is_dir():
        return _auto_compact_logs_only("repo_root_missing")

    push_status = check_remote_push_status(repo_root, branch, wt_path, base_commit=base_commit)
    if push_status.get("dirty"):
        return _auto_compact_logs_only("uncommitted_changes_preserved", {"attempted": True, "push_status": push_status})

    zero_changes = bool(push_status.get("zero_changes"))
    merged = bool(push_status.get("is_merged_into_main"))
    pushed = bool(push_status.get("is_pushed_to_remote"))
    req_push = bool(settings.get("require_git_push_before_cleanup", True))
    allow_zero = bool(settings.get("auto_cleanup_zero_change", True))
    allow_merged = bool(settings.get("auto_cleanup_merged_to_main", True))

    should_clean = False
    clean_reason = ""
    if status in ("failed", "cancelled") and zero_changes and allow_zero:
        should_clean = True
        clean_reason = "failed_zero_change_auto_reclaim"
    elif status == "completed":
        if zero_changes and allow_zero:
            should_clean = True
            clean_reason = "completed_zero_change_auto_reclaim"
        elif pushed:
            should_clean = True
            clean_reason = "completed_pushed_auto_reclaim"
        elif merged and allow_merged:
            should_clean = True
            clean_reason = "completed_merged_auto_reclaim"
        elif not req_push:
            should_clean = True
            clean_reason = "completed_no_push_gate_auto_reclaim"

    if not should_clean:
        return _auto_compact_logs_only(
            "unpushed_unmerged_changes_preserved",
            {"attempted": True, "push_status": push_status},
        )

    res, is_err = cleanup_task_worktree(
        state_root=state_root,
        task_id=task_id,
        delete_branch=True,
        clean_logs=str(settings.get("default_clean_logs", "compact")),
        require_pushed=req_push,
        allow_zero_change=allow_zero,
        allow_merged_to_main=allow_merged,
        force=False,
    )
    rollout_cleanup: Optional[Dict[str, Any]] = None
    if settings.get("auto_cleanup_codex_rollouts", True):
        try:
            protected = collect_protected_session_ids(state_root)
            rollout_cleanup = cleanup_expired_codex_rollouts(
                retention_days=int(settings.get("codex_rollout_retention_days", 3)),
                protected_session_ids=protected,
                dry_run=False,
            )
        except Exception:
            rollout_cleanup = None
    return {
        "attempted": True,
        "cleaned": not is_err and bool(res.get("cleaned")),
        "reason": clean_reason if not is_err else (res.get("error") or "auto_cleanup_failed"),
        "freed_size_mb": res.get("freed_size_mb", 0.0),
        "branch_deleted": res.get("branch_deleted", False),
        "codex_rollouts": rollout_cleanup,
    }


def collect_protected_session_ids(
    state_root: Path,
    extra_roots: Optional[List[Path]] = None,
) -> set[str]:
    """Collect session IDs belonging to active/running tasks so their rollout JSONLs are never deleted."""
    protected: set[str] = set()
    roots = [state_root, *(extra_roots or [])]
    for root in roots:
        tasks_dir = Path(root) / "tasks"
        if not tasks_dir.is_dir():
            continue
        for meta_path in tasks_dir.glob("*/meta.json"):
            meta = read_meta(meta_path)
            if not meta:
                continue
            if str(meta.get("status") or "") in ("starting", "running"):
                sid = str(meta.get("session_id") or "").strip()
                if sid:
                    protected.add(sid)
    return protected


def cleanup_expired_codex_rollouts(
    *,
    retention_days: int = 3,
    protected_session_ids: Optional[set[str]] = None,
    dry_run: bool = False,
    sessions_root: Optional[Path] = None,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """Safely prune expired Codex rollout JSONL files under `~/.codex/sessions` to curb C: drive growth.

    Never deletes files newer than `retention_days` or files matching any active/protected `session_id`.
    """
    days = max(1, int(retention_days))
    root = Path(sessions_root) if sessions_root is not None else (codex_home_dir() / "sessions")
    protected = {s for s in (protected_session_ids or set()) if s}
    if not root.is_dir():
        return {
            "sessions_root": str(root),
            "retention_days": days,
            "dry_run": dry_run,
            "deleted_files": 0,
            "candidate_files": 0,
            "freed_bytes": 0,
            "freed_mb": 0.0,
            "skipped_protected": 0,
            "errors": 0,
        }

    cutoff = (now_ts if now_ts is not None else time.time()) - (days * 86400.0)
    candidate_files = 0
    deleted_files = 0
    freed_bytes = 0
    skipped_protected = 0
    errors = 0

    for path in root.rglob("*.jsonl"):
        if not path.is_file():
            continue
        try:
            st = path.stat()
        except OSError:
            continue
        if st.st_mtime >= cutoff:
            continue
        name = path.name
        if any(sid in name for sid in protected):
            skipped_protected += 1
            continue
        candidate_files += 1
        if dry_run:
            freed_bytes += st.st_size
            continue
        try:
            path.unlink()
            deleted_files += 1
            freed_bytes += st.st_size
        except OSError:
            errors += 1

    if not dry_run:
        # Remove empty date folders bottom-up while keeping the root `sessions/` directory itself.
        for dir_path in sorted((p for p in root.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
            try:
                if not any(dir_path.iterdir()):
                    dir_path.rmdir()
            except OSError:
                pass

    return {
        "sessions_root": str(root),
        "retention_days": days,
        "dry_run": dry_run,
        "candidate_files": candidate_files,
        "deleted_files": deleted_files,
        "freed_bytes": freed_bytes,
        "freed_mb": round(freed_bytes / (1024.0 * 1024.0), 2),
        "skipped_protected": skipped_protected,
        "errors": errors,
    }


def cleanup_stale_worktrees(
    *,
    state_root: Path,
    dry_run: bool = True,
    require_pushed: bool = True,
    allow_zero_change: bool = True,
    allow_merged_to_main: bool = True,
    clean_logs: str = "compact",
    delete_branch: bool = True,
    extra_roots: Optional[List[Path]] = None,
    cleanup_codex_rollouts: bool = False,
    codex_rollout_retention_days: int = 3,
    sessions_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Scan finished tasks with leftover worktrees or heavy logs across primary + legacy roots."""
    snapshot = inspect_worktrees(state_root, extra_roots=extra_roots, max_items=500)
    candidates: List[Dict[str, Any]] = []
    cleaned: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []

    for item in snapshot["items"]:
        if item.get("status") in ("starting", "running"):
            continue
        needs_clean = item["worktree_exists"] or item["heavy_logs_size_mb"] > 0.05
        if not needs_clean:
            continue
        if item.get("quarantined"):
            skipped.append({"task_id": item["task_id"], "reason": "降智隔离待审（需显式 force 清理）"})
            continue
        push = item.get("push_status") or {}
        if item["worktree_exists"] and push.get("dirty"):
            skipped.append({"task_id": item["task_id"], "reason": "存在未提交脏改动"})
            continue
        safe_zero = bool(allow_zero_change and push.get("zero_changes"))
        safe_merged = bool(allow_merged_to_main and push.get("is_merged_into_main"))
        safe_pushed = bool(push.get("is_pushed_to_remote"))
        if item["worktree_exists"] and require_pushed and not (safe_pushed or safe_zero or safe_merged):
            skipped.append({"task_id": item["task_id"], "reason": "尚未 git push 到远端且未合入主线"})
            continue
        candidates.append(item)
        if not dry_run:
            target_root = Path(item.get("state_root") or state_root)
            res, is_err = cleanup_task_worktree(
                state_root=target_root,
                task_id=item["task_id"],
                delete_branch=delete_branch,
                clean_logs=clean_logs,
                require_pushed=require_pushed,
                allow_zero_change=allow_zero_change,
                allow_merged_to_main=allow_merged_to_main,
                allow_network_ls_remote=False,
                force=False,
            )
            if is_err:
                skipped.append({"task_id": item["task_id"], "reason": res.get("error") or "清理失败"})
            else:
                cleaned.append(res)

    rollout_cleanup: Optional[Dict[str, Any]] = None
    if cleanup_codex_rollouts:
        protected = collect_protected_session_ids(state_root, extra_roots=extra_roots)
        rollout_cleanup = cleanup_expired_codex_rollouts(
            retention_days=codex_rollout_retention_days,
            protected_session_ids=protected,
            dry_run=dry_run,
            sessions_root=sessions_root,
        )

    return {
        "dry_run": dry_run,
        "require_pushed": require_pushed,
        "allow_zero_change": allow_zero_change,
        "allow_merged_to_main": allow_merged_to_main,
        "clean_logs_mode": clean_logs,
        "candidate_count": len(candidates),
        "candidates": [
            {
                "task_id": c["task_id"],
                "state_root": c.get("state_root"),
                "branch": c["branch"],
                "worktree_size_mb": c["worktree_size_mb"],
                "heavy_logs_size_mb": c["heavy_logs_size_mb"],
                "is_pushed_to_remote": (c.get("push_status") or {}).get("is_pushed_to_remote"),
                "is_merged_into_main": (c.get("push_status") or {}).get("is_merged_into_main"),
                "zero_changes": (c.get("push_status") or {}).get("zero_changes"),
            }
            for c in candidates
        ],
        "cleaned": cleaned,
        "skipped": skipped,
        "codex_rollouts": rollout_cleanup,
    }
