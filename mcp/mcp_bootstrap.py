#!/usr/bin/env python3
"""Thin persistent MCP stdio bootstrapper with full-plugin topological hot reload.

Architecture:
- This thin shell stays resident for the lifetime of the MCP stdio pipe and owns only
  non-discardable process-level state (`sys.modules["_relay_shared_state"]`):
  stdout write lock, active task/client registries, inflight thread list, startup gate,
  proxy registry, UI capability flag, and reload telemetry.
- ALL plugin Python modules (`castor_platform` .. `relay_engine` .. `opencode_runtime` ..
  `server`) are loaded dynamically and checked for `(st_mtime_ns, st_size)` changes before
  every incoming JSON-RPC message.
- When ANY `.py` file under `mcp/` changes on disk:
  1. Pre-compile syntax check runs on every modified file BEFORE touching live modules
     (partial writes or syntax errors are rejected safely without crashing the MCP server).
  2. Changed modules and their downstream dependents (ending with `server`) are reloaded
     in strict topological order under a single lock.
  3. Existing background task threads keep running uninterrupted with zero stdio drop;
     new tool calls, `tools/list`, `resources/read`, and `relay_monitor` immediately use
     the updated code.
"""

from __future__ import annotations

import atexit
import datetime
import importlib
import importlib.util
import json
import signal
import sys
import threading
import types
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

SHARED_STATE_MODULE_NAME = "_relay_shared_state"

# Strict topological order from leaf utilities up to `server`.
# Reloading from the earliest changed index through `server` guarantees every
# `from X import Y` binding in downstream modules is cleanly refreshed.
DEFAULT_MODULE_ORDER: Tuple[str, ...] = (
    "castor_platform",
    "windows_process",
    "node_gate",
    "relay_guards",
    "cloud_rules",
    "telemetry",
    "smtp_notifier",
    "top_p_monitor",
    "worktree_manager",
    "sandbox_runner",
    "codex_runtime",
    "opencode_runtime",
    "relay_engine",
    "agy_conversations",
    "server",
)


def ensure_shared_state() -> types.ModuleType:
    """Create or return the process-wide persistent state module surviving all reloads."""
    mod = sys.modules.get(SHARED_STATE_MODULE_NAME)
    if mod is not None:
        return mod
    mod = types.ModuleType(SHARED_STATE_MODULE_NAME)
    mod.STDOUT_LOCK = threading.Lock()
    mod.ACTIVE_LOCK = threading.Lock()
    mod.ACTIVE_BY_REQ_ID = {}
    mod.ACTIVE_BY_TASK_ID = {}
    mod.CLAIMED_TASKS = set()
    mod.INFLIGHT_THREADS = []
    mod.LOG_LEVEL_LOCK = threading.Lock()
    mod.STARTUP_GATE_LOCK = threading.Lock()
    mod.STARTUP_SEMAPHORE_LIMIT = 4
    mod.STARTUP_SEMAPHORE = threading.BoundedSemaphore(4)
    mod.PROXY_REGISTRY_LOCK = threading.Lock()
    mod.PROXY_REGISTRY = {}
    mod.CLOUD_RULES_POLLER_LOCK = threading.Lock()
    mod.CLOUD_RULES_POLLER = {"thread": None, "stop": threading.Event(), "state_root": None}
    mod.UI_STATE = {"client_supports_ui": False, "client_log_level": None}
    mod.RELOAD_META = {
        "bootstrap_active": True,
        "reload_count": 0,
        "last_reload_at": None,
        "last_reloaded_modules": [],
        "last_error": None,
        "watched_modules": list(DEFAULT_MODULE_ORDER),
    }
    sys.modules[SHARED_STATE_MODULE_NAME] = mod
    return mod


def _utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _log_stderr(msg: str) -> None:
    sys.stderr.write(f"[{_utc_now()}] [codex-relay-castor-bootstrap] {msg}\n")
    sys.stderr.flush()


class HotReloadManager:
    """Tracks `mcp/*.py` file stats and performs atomic, topology-ordered hot reloads."""

    def __init__(
        self,
        mcp_dir: Path = BASE_DIR,
        module_order: Sequence[str] = DEFAULT_MODULE_ORDER,
    ) -> None:
        self.mcp_dir = Path(mcp_dir).resolve()
        self.module_order: Tuple[str, ...] = tuple(module_order)
        self._lock = threading.Lock()
        self._mtimes: Dict[str, Tuple[int, int]] = {}
        self.shared_state = ensure_shared_state()
        self.shared_state.RELOAD_META["watched_modules"] = list(self.module_order)
        self.current_server: Optional[types.ModuleType] = None

    def _stat_module(self, name: str) -> Optional[Tuple[int, int]]:
        p = self.mcp_dir / f"{name}.py"
        try:
            st = p.stat()
            return (int(st.st_mtime_ns), int(st.st_size))
        except OSError:
            return None

    def _snapshot_stats(self) -> Dict[str, Tuple[int, int]]:
        snap: Dict[str, Tuple[int, int]] = {}
        for name in self.module_order:
            sig = self._stat_module(name)
            if sig is not None:
                snap[name] = sig
        return snap

    def _sync_ui_state_to_server(self, srv: types.ModuleType) -> None:
        ui = self.shared_state.UI_STATE
        if hasattr(srv, "CLIENT_SUPPORTS_UI"):
            srv.CLIENT_SUPPORTS_UI = bool(ui.get("client_supports_ui", False))
        if hasattr(srv, "CLIENT_LOG_LEVEL"):
            srv.CLIENT_LOG_LEVEL = ui.get("client_log_level")

    def sync_ui_state_from_server(self) -> None:
        srv = self.current_server
        if srv is None:
            return
        ui = self.shared_state.UI_STATE
        if hasattr(srv, "CLIENT_SUPPORTS_UI"):
            ui["client_supports_ui"] = bool(srv.CLIENT_SUPPORTS_UI)
        if hasattr(srv, "CLIENT_LOG_LEVEL"):
            ui["client_log_level"] = srv.CLIENT_LOG_LEVEL

    def load_initial(self) -> types.ModuleType:
        with self._lock:
            if str(self.mcp_dir) not in sys.path:
                sys.path.insert(0, str(self.mcp_dir))
            self._mtimes = self._snapshot_stats()
            srv = importlib.import_module("server")
            self._sync_ui_state_to_server(srv)
            self.current_server = srv
            return srv

    def _precompile_check(self, module_names: Sequence[str]) -> Optional[str]:
        """Compile all target files before reloading so syntax/partial-write errors never break live state."""
        for name in module_names:
            p = self.mcp_dir / f"{name}.py"
            if not p.is_file():
                continue
            try:
                src = p.read_text(encoding="utf-8")
                compile(src, str(p), "exec")
            except (OSError, SyntaxError, ValueError) as exc:
                return f"{name}.py: {exc}"
        return None

    def reload_if_needed(self) -> Dict[str, Any]:
        """Check file stats and reload changed modules + downstream dependents up to `server`."""
        if self.current_server is None:
            self.load_initial()
            return {"reloaded": [], "error": None}

        # Fast-path stat scan without taking lock when nothing changed
        changed_fast = False
        for name in self.module_order:
            if self._stat_module(name) != self._mtimes.get(name):
                changed_fast = True
                break
        if not changed_fast:
            return {"reloaded": [], "error": None}

        with self._lock:
            cur_snap = self._snapshot_stats()
            changed = [name for name in self.module_order if cur_snap.get(name) != self._mtimes.get(name)]
            if not changed:
                return {"reloaded": [], "error": None}

            # Determine minimal topological slice from earliest changed module through `server`
            earliest_idx = min(self.module_order.index(name) for name in changed)
            to_reload: List[str] = [
                name
                for name in self.module_order[earliest_idx:]
                if (name in cur_snap) and (name in sys.modules or name == "server")
            ]

            compile_err = self._precompile_check(changed)
            if compile_err:
                self.shared_state.RELOAD_META["last_error"] = f"precompile failed ({compile_err})"
                _log_stderr(f"热重载预编译校验失败，已保留旧版模块继续服务：{compile_err}")
                return {"reloaded": [], "error": compile_err}

            self.sync_ui_state_from_server()
            # Evict stale .pyc for changed modules so same-size edits within the same second always recompile
            for name in changed:
                src_p = self.mcp_dir / f"{name}.py"
                try:
                    pyc_p = Path(importlib.util.cache_from_source(str(src_p)))
                    if pyc_p.is_file():
                        pyc_p.unlink()
                except OSError:
                    pass
            importlib.invalidate_caches()
            reloaded_names: List[str] = []
            try:
                for name in to_reload:
                    if name in sys.modules:
                        mod = importlib.reload(sys.modules[name])
                    else:
                        mod = importlib.import_module(name)
                    reloaded_names.append(name)
                    if name == "server":
                        self._sync_ui_state_to_server(mod)
                        self.current_server = mod
                self._mtimes = cur_snap
                meta = self.shared_state.RELOAD_META
                meta["reload_count"] = int(meta.get("reload_count") or 0) + 1
                meta["last_reload_at"] = _utc_now()
                meta["last_reloaded_modules"] = reloaded_names
                meta["last_error"] = None
                _log_stderr(f"热重载完成 (#{meta['reload_count']})：{', '.join(reloaded_names)}")
                return {"reloaded": reloaded_names, "error": None}
            except Exception as exc:
                err_text = f"{type(exc).__name__}: {exc}"
                self.shared_state.RELOAD_META["last_error"] = err_text
                _log_stderr(f"热重载异常，保留当前 server 实例继续服务：{err_text}")
                return {"reloaded": reloaded_names, "error": err_text}


def main() -> int:
    manager = HotReloadManager()
    srv = manager.load_initial()

    srv.configure_stdio()
    srv.TASKS_ROOT.mkdir(parents=True, exist_ok=True)
    srv.WORKTREES_ROOT.mkdir(parents=True, exist_ok=True)

    def _cleanup_latest() -> None:
        cur = manager.current_server
        if cur is not None and hasattr(cur, "cleanup_all_active"):
            cur.cleanup_all_active()

    atexit.register(_cleanup_latest)
    try:
        srv._reap_finished_task_processes()
    except Exception:
        pass

    def _on_sig(signum: int, _frame: Any) -> None:
        _log_stderr(f"收到信号 {signum}，正在关闭活跃任务。")
        _cleanup_latest()
        sys.exit(0)

    signal.signal(signal.SIGTERM, _on_sig)
    signal.signal(signal.SIGINT, _on_sig)

    try:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            manager.reload_if_needed()
            cur = manager.current_server or srv
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                cur.send_error(None, -32700, f"JSON 解析错误：{exc}")
                continue
            if isinstance(msg, dict):
                cur.handle_message(msg)
                manager.sync_ui_state_from_server()
        with manager.shared_state.ACTIVE_LOCK:
            threads = list(manager.shared_state.INFLIGHT_THREADS)
        for th in threads:
            th.join(timeout=5.0)
    finally:
        _cleanup_latest()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
