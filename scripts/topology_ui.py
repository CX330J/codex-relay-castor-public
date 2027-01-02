#!/usr/bin/env python3
"""Standalone read-only local topology visualizer for Codex Relay Castor.

Zero side effects: only reads task meta.json and cloud rule sync state files.
Default URL: http://127.0.0.1:8787
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787
STATE_CACHE_TTL_SEC = 3.0
DIR_SCAN_TTL_SEC = 30.0

_CACHE_LOCK = threading.Lock()
_META_CACHE: Dict[str, Tuple[int, Optional[Dict[str, Any]]]] = {}
_DIR_CACHE: Dict[str, Tuple[float, List[Tuple[float, Path]]]] = {}
_STATE_CACHE: Dict[Tuple[str, int], Tuple[float, bytes]] = {}


def default_state_root() -> Path:
    override = os.environ.get("RELAY_CASTOR_STATE_DIR")
    if override and override.strip():
        return Path(override.strip()).expanduser().resolve()
    if os.name == "nt" and Path("D:/castor-logs").is_dir():
        return Path("D:/castor-logs/codex-relay-castor").resolve()
    return (Path.home() / ".gemini" / "codex-relay-castor").resolve()


def _safe_read_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _task_rank(item: Dict[str, Any]) -> tuple[int, str]:
    status = str(item.get("status") or "").lower()
    if status == "running":
        bucket = 0
    elif item.get("degraded"):
        bucket = 2
    elif status in ("failed", "error", "blocked"):
        bucket = 1
    else:
        bucket = 3
    return (bucket, str(item.get("updated_at") or ""))


def _safe_read_meta_cached(mp: Path) -> Optional[Dict[str, Any]]:
    try:
        st = mp.stat()
    except OSError:
        return None
    key = str(mp)
    with _CACHE_LOCK:
        hit = _META_CACHE.get(key)
        if hit is not None and hit[0] == st.st_mtime_ns:
            return hit[1]
    data = _safe_read_json(mp)
    with _CACHE_LOCK:
        if len(_META_CACHE) > 2000:
            _META_CACHE.clear()
        _META_CACHE[key] = (st.st_mtime_ns, data)
    return data


def _list_recent_meta_paths(tasks_dir: Path, limit: int) -> List[Path]:
    key = str(tasks_dir)
    now = time.monotonic()
    with _CACHE_LOCK:
        cached = _DIR_CACHE.get(key)
        if cached is not None and (now - cached[0]) < DIR_SCAN_TTL_SEC:
            return [p for _, p in cached[1][:limit]]
    candidates: List[Tuple[float, Path]] = []
    if tasks_dir.is_dir():
        try:
            with os.scandir(tasks_dir) as it:
                for entry in it:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    mp = Path(entry.path) / "meta.json"
                    try:
                        candidates.append((entry.stat(follow_symlinks=False).st_mtime, mp))
                    except OSError:
                        continue
        except OSError:
            pass
    candidates.sort(key=lambda x: x[0], reverse=True)
    kept = candidates[: max(limit, 80)]
    with _CACHE_LOCK:
        _DIR_CACHE[key] = (now, kept)
    return [p for _, p in kept[:limit]]


def build_topology_state(state_root: Path, *, limit: int = 40) -> Dict[str, Any]:
    """Read-only snapshot builder joining task metadata, handoff chains, and cloud rules."""
    root = Path(state_root)
    tasks_dir = root / "tasks"
    sync_state = _safe_read_json(root / "cloud_rules_sync_state.json") or {}
    cache_state = _safe_read_json(root / "cloud_rules_cache.json") or {}
    limits_raw = (cache_state.get("rules") or {}).get("thresholds") or {}
    hard_turns = int(limits_raw.get("hard_max_turns") or 130)
    hard_calls = int(limits_raw.get("hard_max_calls") or 140)
    hard_ctx = int(limits_raw.get("hard_max_context_tokens") or 400000)

    items: List[Dict[str, Any]] = []
    for mp in _list_recent_meta_paths(tasks_dir, max(1, int(limit))):
        m = _safe_read_meta_cached(mp)
        if not m:
            continue
        deg = m.get("degradation") if isinstance(m.get("degradation"), dict) else {}
        rs = m.get("relay_state") if isinstance(m.get("relay_state"), dict) else {}
        metrics = rs.get("metrics") if isinstance(rs.get("metrics"), dict) else {}
        raw_segs = m.get("segments") if isinstance(m.get("segments"), list) else []
        cur_seg = int(m.get("chain_segment") or 1)
        cur_model = str(m.get("effective_model") or "")
        ctx_limit = int(m.get("effective_context_window") or (1000000 if any(k in cur_model.lower() for k in ("gemini", "neon")) else hard_ctx))
        items.append(
            {
                "task_id": str(m.get("task_id") or mp.parent.name),
                "title": str(m.get("title") or "")[:120],
                "status": str(m.get("status") or "unknown"),
                "backend": str(m.get("cli_backend") or "codex"),
                "model": cur_model,
                "effort": str(m.get("effective_reasoning_effort") or ""),
                "chain_id": str(m.get("chain_id") or m.get("task_id") or mp.parent.name),
                "chain_segment": cur_seg,
                "parent_task_id": m.get("parent_task_id"),
                "review_source_task_id": m.get("review_source_task_id"),
                "created_at": m.get("created_at"),
                "updated_at": m.get("updated_at"),
                "current_activity": str(m.get("current_activity") or "")[:160],
                "error_summary": str(m.get("error_summary") or "")[:200],
                "user_turns": int(metrics.get("user_turns") or 0),
                "assistant_turns": int(metrics.get("assistant_turns") or 0),
                "tool_calls": int(metrics.get("tool_calls") or 0),
                "context_input_tokens": int(metrics.get("context_input_tokens") or 0),
                "hard_max_turns": hard_turns,
                "hard_max_calls": hard_calls,
                "context_limit": ctx_limit,
                "min_top_p": deg.get("min_top_p"),
                "degraded": bool(deg.get("degraded") or deg.get("rejected") or deg.get("quarantined")),
                "segments": [
                    {
                        "segment": s.get("segment"),
                        "assistant_turns": s.get("assistant_turns"),
                        "context_input_tokens": s.get("context_input_tokens"),
                        "handed_off_at": s.get("handed_off_at"),
                    }
                    for s in raw_segs
                    if isinstance(s, dict)
                ],
            }
        )

    # Active running tasks pinned on top, finished/demoted below
    items.sort(key=lambda x: (_task_rank(x)[0], x.get("updated_at") or ""), reverse=False)
    # Within each bucket sort newest updated_at first
    buckets: Dict[int, List[Dict[str, Any]]] = {0: [], 1: [], 2: [], 3: []}
    for it in items:
        buckets[_task_rank(it)[0]].append(it)
    ordered: List[Dict[str, Any]] = []
    for b in (0, 1, 2, 3):
        buckets[b].sort(key=lambda x: str(x.get("updated_at") or ""), reverse=True)
        ordered.extend(buckets[b])

    chains_map: Dict[str, List[Dict[str, Any]]] = {}
    for it in ordered:
        chains_map.setdefault(it["chain_id"], []).append(it)
    chains = [
        {
            "chain_id": cid,
            "has_running": any(t["status"] == "running" for t in members),
            "has_degraded": any(t["degraded"] for t in members),
            "latest_updated_at": max((str(t.get("updated_at") or "") for t in members), default=""),
            "members": sorted(members, key=lambda t: (t["chain_segment"], str(t.get("created_at") or ""))),
        }
        for cid, members in chains_map.items()
    ]
    chains.sort(key=lambda c: (0 if c["has_running"] else 1, 0 if not c["has_degraded"] else 1, c["latest_updated_at"]), reverse=False)
    # Re-sort non-running newest first while keeping running pinned on top
    running_chains = sorted([c for c in chains if c["has_running"]], key=lambda c: c["latest_updated_at"], reverse=True)
    other_chains = sorted([c for c in chains if not c["has_running"]], key=lambda c: c["latest_updated_at"], reverse=True)

    summary = {
        "total": len(ordered),
        "running": sum(1 for t in ordered if t["status"] == "running"),
        "completed": sum(1 for t in ordered if t["status"] == "completed"),
        "degraded": sum(1 for t in ordered if t["degraded"]),
        "failed": sum(1 for t in ordered if t["status"] in ("failed", "error", "blocked")),
    }
    return {
        "generated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "read_only": True,
        "state_root": str(root),
        "cloud_rules": {
            "active_revision": sync_state.get("active_revision") or (cache_state.get("rules") or {}).get("revision") or "bundled",
            "last_status": sync_state.get("last_status"),
            "last_checked_at": sync_state.get("last_checked_at"),
            "last_error": sync_state.get("last_error"),
        },
        "limits": {"hard_max_turns": hard_turns, "hard_max_calls": hard_calls, "hard_max_context_tokens": hard_ctx},
        "summary": summary,
        "chains": running_chains + other_chains,
        "tasks": ordered,
    }


def make_handler(state_root: Path, html_path: Path, limit: int):
    class TopologyHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send(self, code: int, content_type: str, body: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path
            if path in ("/", "/index.html", "/topology.html"):
                if not html_path.is_file():
                    self._send(404, "text/plain; charset=utf-8", b"topology.html not found")
                    return
                self._send(200, "text/html; charset=utf-8", html_path.read_bytes())
                return
            if path == "/health":
                payload = json.dumps({"ok": True, "read_only": True}, ensure_ascii=False).encode("utf-8")
                self._send(200, "application/json; charset=utf-8", payload)
                return
            if path == "/api/state":
                cache_key = (str(state_root), limit)
                now = time.monotonic()
                with _CACHE_LOCK:
                    hit = _STATE_CACHE.get(cache_key)
                    if hit is not None and (now - hit[0]) < STATE_CACHE_TTL_SEC:
                        self._send(200, "application/json; charset=utf-8", hit[1])
                        return
                data = build_topology_state(state_root, limit=limit)
                payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
                with _CACHE_LOCK:
                    _STATE_CACHE[cache_key] = (now, payload)
                self._send(200, "application/json; charset=utf-8", payload)
                return
            self._send(404, "application/json; charset=utf-8", b'{"error":"not_found"}')

    return TopologyHandler


def main() -> int:
    parser = argparse.ArgumentParser(description="Codex Relay Castor 只读本地拓扑可视化服务")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--state-dir", default="")
    parser.add_argument("--limit", type=int, default=40)
    args = parser.parse_args()

    state_root = Path(args.state_dir).expanduser().resolve() if args.state_dir else default_state_root()
    html_path = Path(__file__).resolve().parent / "topology.html"
    server = ThreadingHTTPServer((args.host, args.port), make_handler(state_root, html_path, args.limit))
    print(f"Codex Relay Castor 只读拓扑面板已启动: http://{args.host}:{args.port} (state: {state_root})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
