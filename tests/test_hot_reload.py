"""Tests for full-plugin topological hot reload (`mcp_bootstrap.HotReloadManager`)."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

MCP_DIR = Path(__file__).resolve().parent.parent / "mcp"
if str(MCP_DIR) not in sys.path:
    sys.path.insert(0, str(MCP_DIR))

import mcp_bootstrap


def _touch_new_content(path: Path, content: str) -> None:
    prev_ns = path.stat().st_mtime_ns if path.exists() else 0
    path.write_text(content, encoding="utf-8")
    cur_ns = path.stat().st_mtime_ns
    if cur_ns <= prev_ns:
        bumped = prev_ns + 10_000_000
        os.utime(path, ns=(bumped, bumped))


def test_full_plugin_hot_reload_preserves_state_and_handles_syntax_errors(tmp_path: Path) -> None:
    # Build an isolated miniature plugin module graph (leaf -> mid -> server)
    mod_prefix = f"_hr_test_{int(time.time() * 1000)}"
    leaf_name = f"{mod_prefix}_leaf"
    mid_name = f"{mod_prefix}_mid"
    srv_name = "server"

    leaf_path = tmp_path / f"{leaf_name}.py"
    mid_path = tmp_path / f"{mid_name}.py"
    srv_path = tmp_path / "server.py"

    leaf_path.write_text("VALUE = 'v1'\n", encoding="utf-8")
    mid_path.write_text(f"from {leaf_name} import VALUE\ndef get_mid(): return f'mid:{{VALUE}}'\n", encoding="utf-8")
    srv_path.write_text(
        f"import sys\n"
        f"from {mid_name} import get_mid\n"
        f"_S = sys.modules['_relay_shared_state']\n"
        f"ACTIVE_BY_TASK_ID = _S.ACTIVE_BY_TASK_ID\n"
        f"CLIENT_SUPPORTS_UI = bool(_S.UI_STATE.get('client_supports_ui', False))\n"
        f"def version_tag(): return 'srv-v1:' + get_mid()\n",
        encoding="utf-8",
    )

    saved_server = sys.modules.pop("server", None)
    saved_shared = sys.modules.pop(mcp_bootstrap.SHARED_STATE_MODULE_NAME, None)
    sys.path.insert(0, str(tmp_path))
    try:
        mgr = mcp_bootstrap.HotReloadManager(
            mcp_dir=tmp_path,
            module_order=(leaf_name, mid_name, srv_name),
        )
        srv1 = mgr.load_initial()
        assert srv1.version_tag() == "srv-v1:mid:v1"

        # Simulate active task + UI capability in resident shared state
        srv1.ACTIVE_BY_TASK_ID["running-task-1"] = {"pid": 12345}
        srv1.CLIENT_SUPPORTS_UI = True
        mgr.sync_ui_state_from_server()

        # Fast-path no-op when nothing changed
        noop = mgr.reload_if_needed()
        assert noop == {"reloaded": [], "error": None}
        assert mgr.shared_state.RELOAD_META["reload_count"] == 0

        # 1) Change leaf module -> cascades through mid -> server
        _touch_new_content(leaf_path, "VALUE = 'v2'\n")
        res1 = mgr.reload_if_needed()
        assert res1["error"] is None
        assert res1["reloaded"] == [leaf_name, mid_name, "server"]
        assert mgr.current_server.version_tag() == "srv-v1:mid:v2"
        # Shared active task & UI flag survived reload untouched!
        assert mgr.current_server.ACTIVE_BY_TASK_ID["running-task-1"] == {"pid": 12345}
        assert mgr.current_server.CLIENT_SUPPORTS_UI is True
        assert mgr.shared_state.RELOAD_META["reload_count"] == 1

        # 2) Change server.py itself -> only server reloads, state still preserved
        _touch_new_content(
            srv_path,
            f"import sys\n"
            f"from {mid_name} import get_mid\n"
            f"_S = sys.modules['_relay_shared_state']\n"
            f"ACTIVE_BY_TASK_ID = _S.ACTIVE_BY_TASK_ID\n"
            f"CLIENT_SUPPORTS_UI = bool(_S.UI_STATE.get('client_supports_ui', False))\n"
            f"def version_tag(): return 'srv-v2:' + get_mid()\n",
        )
        res2 = mgr.reload_if_needed()
        assert res2["error"] is None
        assert res2["reloaded"] == ["server"]
        assert mgr.current_server.version_tag() == "srv-v2:mid:v2"
        assert mgr.current_server.ACTIVE_BY_TASK_ID["running-task-1"] == {"pid": 12345}
        assert mgr.shared_state.RELOAD_META["reload_count"] == 2

        # 3) Write broken syntax -> precompile rejects safely, old module keeps serving
        _touch_new_content(leaf_path, "VALUE = 'broken\n")
        res3 = mgr.reload_if_needed()
        assert res3["reloaded"] == []
        assert res3["error"] is not None
        assert mgr.current_server.version_tag() == "srv-v2:mid:v2"
        assert mgr.shared_state.RELOAD_META["last_error"] is not None

        # 4) Fix syntax -> recovers cleanly on next call
        _touch_new_content(leaf_path, "VALUE = 'v3'\n")
        res4 = mgr.reload_if_needed()
        assert res4["error"] is None
        assert res4["reloaded"] == [leaf_name, mid_name, "server"]
        assert mgr.current_server.version_tag() == "srv-v2:mid:v3"
        assert mgr.shared_state.RELOAD_META["last_error"] is None
        assert mgr.shared_state.RELOAD_META["reload_count"] == 3
    finally:
        if str(tmp_path) in sys.path:
            sys.path.remove(str(tmp_path))
        for name in (leaf_name, mid_name, "server", mcp_bootstrap.SHARED_STATE_MODULE_NAME):
            sys.modules.pop(name, None)
        if saved_shared is not None:
            sys.modules[mcp_bootstrap.SHARED_STATE_MODULE_NAME] = saved_shared
        if saved_server is not None:
            sys.modules["server"] = saved_server
