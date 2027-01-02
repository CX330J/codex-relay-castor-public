"""Tests for L1/L2 sandbox safety, MCP stdio protocol (Desktop UI vs CLI no-UI), manifests, and hook."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "mcp"))

from sandbox_runner import (
    build_docker_exec_command,
    build_l1_sanitized_env,
    is_dangerous_mount_path,
    validate_proxy_url,
)


class TestSandboxAndMcpProtocol(unittest.TestCase):
    def test_l1_env_sanitization_and_l2_guards(self) -> None:
        sample_env = {
            "PATH": "/usr/bin",
            "OPENAI_BASE_URL": "https://api.relay.example/v1",
            "AWS_SECRET_ACCESS_KEY": "placeholder_val",
            "GH_TOKEN": "placeholder_val",
            "CUSTOM_PRIVATE_KEY": "placeholder_val",
        }
        cleaned, stripped = build_l1_sanitized_env(sample_env)
        self.assertIn("OPENAI_BASE_URL", cleaned)
        self.assertIn("PATH", cleaned)
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", cleaned)
        self.assertNotIn("GH_TOKEN", cleaned)
        self.assertNotIn("CUSTOM_PRIVATE_KEY", cleaned)
        self.assertEqual(set(stripped), {"AWS_SECRET_ACCESS_KEY", "GH_TOKEN", "CUSTOM_PRIVATE_KEY"})

        self.assertIsNotNone(is_dangerous_mount_path(Path.home()))
        self.assertIsNotNone(is_dangerous_mount_path(Path.home() / "Desktop"))
        self.assertIsNotNone(validate_proxy_url("http://user:pass@127.0.0.1:7890"))
        self.assertIsNone(validate_proxy_url("http://host.docker.internal:7890"))

        with tempfile.TemporaryDirectory() as td:
            cmd = build_docker_exec_command(
                workdir=Path(td),
                proxy="http://host.docker.internal:7890",
                container_cmd=["codex", "--version"],
            )
            self.assertIn("--cap-drop=ALL", cmd)
            self.assertIn("--security-opt=no-new-privileges:true", cmd)
            self.assertIn("HOME=/tmp/relay-home", cmd)

    def test_plugin_manifests_have_zero_token_background_config(self) -> None:
        plugin = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(plugin["name"], "relay-castor")
        self.assertEqual(len(plugin["suggestedPrompts"]), 3)

        mcp = json.loads((ROOT / "mcp_config.json").read_text(encoding="utf-8"))
        srv = mcp["mcpServers"]["relay"]
        self.assertEqual(srv["timeoutSeconds"], -1)
        self.assertEqual(srv["tools"]["relay_dispatch"]["background"], "always")
        self.assertEqual(srv["tools"]["relay_resume"]["background"], "always")
        self.assertTrue(srv["tools"]["relay_monitor"]["eager"])

    def _run_mcp_session(self, with_ui: bool) -> list[dict]:
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ)
            env["RELAY_CASTOR_STATE_DIR"] = td
            init_caps: dict = {}
            if with_ui:
                init_caps = {"extensions": {"io.modelcontextprotocol/ui": {"mimeTypes": ["text/html;profile=mcp-app"]}}}
            msgs = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26", "capabilities": init_caps}},
                {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                {"jsonrpc": "2.0", "id": 3, "method": "resources/list", "params": {}},
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "relay_settings", "arguments": {"updates": {"require_git_push_before_cleanup": False}}}},
                {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "relay_monitor", "arguments": {}}},
            ]
            if with_ui:
                msgs.append({"jsonrpc": "2.0", "id": 6, "method": "resources/read", "params": {"uri": "ui://codex-relay-castor/monitor.html"}})
            stdin_payload = "\n".join(json.dumps(m) for m in msgs) + "\n"
            proc = subprocess.run(
                [sys.executable, str(ROOT / "mcp" / "server.py")],
                input=stdin_payload,
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=env,
                timeout=15,
                check=True,
            )
            return [json.loads(ln) for ln in proc.stdout.splitlines() if ln.strip()]

    def test_mcp_desktop_ui_vs_cli_no_ui_modes(self) -> None:
        desktop = {r["id"]: r["result"] for r in self._run_mcp_session(with_ui=True)}
        self.assertEqual(len(desktop[2]["tools"]), 11)
        self.assertEqual(len(desktop[3]["resources"]), 1)
        self.assertEqual(desktop[3]["resources"][0]["uri"], "ui://codex-relay-castor/monitor.html")
        self.assertFalse(desktop[4]["structuredContent"]["settings"]["require_git_push_before_cleanup"])
        self.assertEqual(desktop[5]["structuredContent"]["ui_mode"], "desktop")
        monitor_html = desktop[6]["contents"][0]["text"]
        self.assertIn("Relay 监控面板", monitor_html)
        self.assertIn("toggleAutoRefresh", monitor_html)
        self.assertIn("changeRefreshInterval", monitor_html)
        self.assertIn("立即刷新", monitor_html)

        cli = {r["id"]: r["result"] for r in self._run_mcp_session(with_ui=False)}
        self.assertEqual(len(cli[2]["tools"]), 11)
        self.assertEqual(cli[3]["resources"], [])
        self.assertEqual(cli[5]["structuredContent"]["ui_mode"], "cli_text")
        self.assertIn("CLI 纯文本模式", cli[5]["content"][0]["text"])

    def test_preinvocation_hook_renders_chinese_wakeup_banner(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td) / "state"
            task_dir = state_dir / "tasks" / "demo-hook-1"
            task_dir.mkdir(parents=True)
            (task_dir / "meta.json").write_text(
                json.dumps(
                    {
                        "task_id": "demo-hook-1",
                        "status": "completed",
                        "effective_model": "gpt-6.3-astra",
                        "effective_reasoning_effort": "high",
                        "duration_seconds": 12.5,
                        "relay_state": {
                            "active": True,
                            "matched_keyword": "relay",
                            "chain_segment": 1,
                            "metrics": {
                                "user_turns": 2,
                                "assistant_turns": 26,
                                "context_input_tokens": 92000,
                                "context_percent_of_250k": 36.8,
                                "cache_hit_ratio": 0.91,
                            },
                        },
                        "agy_continuation": {"recommended_action": "ready_for_accept"},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            transcript = Path(td) / "transcript.jsonl"
            transcript.write_text(
                json.dumps({"type": "SYSTEM_MESSAGE", "content": 'Task id "bg1" finished with result: {"task_id":"demo-hook-1","round":1,"status":"completed","workdir":"/tmp"}'}) + "\n",
                encoding="utf-8",
            )
            env = dict(os.environ)
            env["RELAY_CASTOR_STATE_DIR"] = str(state_dir)
            hook_in = json.dumps({"hookEventName": "PreInvocation", "conversationId": "conv-1", "transcriptPath": str(transcript)})
            proc = subprocess.run(
                [sys.executable, str(ROOT / "mcp" / "hook.py")],
                input=hook_in,
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=env,
                timeout=10,
                check=True,
            )
            out = json.loads(proc.stdout)
            md = out["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("Codex Relay Castor · 自动唤醒", md)
            self.assertIn("用户 **2/2** · 助手 **26/130**", md)
            self.assertIn("92K/400K", md)
            self.assertIn("达标可验收", md)


if __name__ == "__main__":
    unittest.main()
