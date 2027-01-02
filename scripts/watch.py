#!/usr/bin/env python3
"""AGY CLI terminal live watcher for Codex Relay Castor (zero UI / zero LLM tokens)."""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MCP_DIR = ROOT / "mcp"
if str(MCP_DIR) not in sys.path:
    sys.path.insert(0, str(MCP_DIR))

from castor_platform import configure_stdio, default_state_root
import telemetry
from worktree_manager import inspect_worktrees


def render_once(state_root: Path, limit: int = 12) -> str:
    settings = telemetry.load_settings(state_root)
    tasks_root = state_root / "tasks"
    metas = []
    if tasks_root.is_dir():
        for d in tasks_root.iterdir():
            m = telemetry.read_meta(d / "meta.json")
            if m:
                metas.append(m)
    metas.sort(key=lambda x: str(x.get("updated_at") or ""), reverse=True)
    wt = inspect_worktrees(state_root)

    lines = [
        "=" * 78,
        f" Codex Relay Castor CLI 终端看板 | 关键词: {', '.join(settings['provider_keywords'])} ({settings['optimization_mode']})",
        f" 活跃工作树: {wt['active_worktrees']} ({wt['total_worktree_size_mb']} MB) | 大日志: {wt['total_heavy_logs_size_mb']} MB | Push 校验: {'开' if settings['require_git_push_before_cleanup'] else '关'}",
        "=" * 78,
    ]
    if not metas:
        lines.append("（暂无任务记录）")
    for m in metas[:limit]:
        ps = m.get("relay_state") or {}
        mt = ps.get("metrics") or {}
        u = mt.get("user_turns", 0)
        a = mt.get("assistant_turns", 0)
        ctx_k = int(mt.get("context_input_tokens", 0)) // 1000
        mode_tag = f"Relay:{ps.get('matched_keyword')}" if ps.get("active") else "原生"
        act = (m.get("agy_continuation") or {}).get("recommended_action") or "-"
        lines.append(
            f"[{m.get('status','?'):9s}] {m.get('task_id','')[:26]:26s} | {mode_tag:14s} | "
            f"U:{u}/2 A:{a:3d}/130 Ctx:{ctx_k:3d}K/400K | {act}"
        )
        lines.append(f"            动态: {m.get('current_activity') or '—'}")
    lines.append("=" * 78)
    return "\n".join(lines)


def main() -> int:
    configure_stdio()
    parser = argparse.ArgumentParser(description="Codex Relay Castor CLI 实时终端看板")
    parser.add_argument("--once", action="store_true", help="仅输出一次后退出")
    parser.add_argument("--interval", type=float, default=2.0, help="刷新间隔秒数")
    parser.add_argument("--limit", type=int, default=12, help="最多显示任务数")
    args = parser.parse_args()

    state_root = default_state_root()
    if args.once:
        print(render_once(state_root, args.limit))
        return 0

    try:
        while True:
            os.system("cls" if os.name == "nt" else "clear")
            print(render_once(state_root, args.limit))
            time.sleep(max(0.5, args.interval))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
