"""Unit tests for read-only Pirten `/v1/session/status` calibration client."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

MCP_DIR = Path(__file__).resolve().parents[1] / "mcp"
if str(MCP_DIR) not in sys.path:
    sys.path.insert(0, str(MCP_DIR))

import pirten_status
import telemetry


class TestPirtenStatus(unittest.TestCase):
    def test_build_status_request_url(self) -> None:
        u1 = pirten_status.build_status_request_url(
            "https://api.pirten.com/v1/session/status",
            model_name="auto/gpt-6.3-astra",
            is_gemini=False,
        )
        self.assertEqual(u1, "https://api.pirten.com/v1/session/status?model=gpt-6.3-astra")

        u2 = pirten_status.build_status_request_url(
            "https://api.pirten.com/v1/session/status",
            model_name="magpie-gemini/pirten-gemini/gemini-4-neon-high",
            is_gemini=True,
        )
        self.assertIn("model=gemini-4-neon-high", u2)
        self.assertIn("protocol=gemini", u2)

    def test_resolve_api_key_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            oc_dir = Path(tmp) / "opencode"
            oc_dir.mkdir(parents=True)
            (oc_dir / "auth.json").write_text(
                json.dumps({"pirten": {"key": "oc_cfg_val"}}),
                encoding="utf-8",
            )
            with mock.patch.object(
                pirten_status,
                "_read_env_or_windows_user_env",
                side_effect=lambda name: {"PIRTEN_API_KEY": "", "OPENAI_API_KEY": "openai_cfg_val"}.get(name, ""),
            ), mock.patch.dict(os.environ, {"XDG_DATA_HOME": tmp}, clear=False):
                self.assertEqual(
                    pirten_status.resolve_status_api_key(provider_hint="custom", is_gemini=False),
                    "oc_cfg_val",
                )
            with mock.patch.object(
                pirten_status,
                "_read_env_or_windows_user_env",
                side_effect=lambda name: {"PIRTEN_API_KEY": "env_cfg_val"}.get(name, ""),
            ), mock.patch.dict(os.environ, {"XDG_DATA_HOME": tmp}, clear=False):
                self.assertEqual(
                    pirten_status.resolve_status_api_key(provider_hint="pirten", is_gemini=False),
                    "env_cfg_val",
                )
            with mock.patch.object(
                pirten_status,
                "_read_env_or_windows_user_env",
                side_effect=lambda name: {
                    "PIRTEN_API_KEY": "gpt_cfg_val",
                    "PIRTEN_GEMINI_API_KEY": "gem_pirten_cfg_val",
                    "GEMINI_API_KEY": "gem_fallback_val",
                }.get(name, ""),
            ), mock.patch.dict(os.environ, {"XDG_DATA_HOME": tmp}, clear=False):
                self.assertEqual(
                    pirten_status.resolve_status_api_key(provider_hint="pirten-gemini", is_gemini=True),
                    "gem_pirten_cfg_val",
                )
            with mock.patch.object(
                pirten_status,
                "_read_env_or_windows_user_env",
                side_effect=lambda name: {
                    "PIRTEN_API_KEY": "gpt_cfg_val",
                    "PIRTEN_GEMINI_API_KEY": "",
                    "GEMINI_API_KEY": "gem_fallback_val",
                }.get(name, ""),
            ), mock.patch.dict(os.environ, {"XDG_DATA_HOME": tmp}, clear=False):
                self.assertEqual(
                    pirten_status.resolve_status_api_key(provider_hint="pirten-gemini", is_gemini=True),
                    "oc_cfg_val",
                )

    def test_client_throttles_and_preserves_rotate_required(self) -> None:
        calls = []
        now = [100.0]

        def fake_fetch(url, headers, timeout_sec):
            calls.append((url, headers, timeout_sec))
            idx = len(calls)
            return {
                "warn_pct": 85,
                "limits": {"turns": 100, "calls": 100, "input_tokens": 250000},
                "session": {
                    "turns_used": 80 if idx == 1 else 82,
                    "calls_used": 81 if idx == 1 else 83,
                    "input_tokens_used": 200000,
                    "handoff_status": "rotate_required" if idx == 1 else "warn",
                },
            }

        client = pirten_status.PirtenStatusClient(fetcher=fake_fetch, clock=lambda: now[0])
        with mock.patch.dict(os.environ, {"PIRTEN_API_KEY": "local_cfg_val"}, clear=False):
            r1 = client.query(
                session_id="sess-1",
                backend="opencode",
                model_name="gemini-4-neon-high",
                is_gemini=True,
                step_index=1,
            )
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][1]["X-Opencode-Session-Id"], "sess-1")
            self.assertIn("protocol=gemini", calls[0][0])
            self.assertEqual(r1["session"]["handoff_status"], "rotate_required")

            # Throttled on step 2 without approaching or elapsed time
            r2 = client.query(
                session_id="sess-1",
                backend="opencode",
                model_name="gemini-4-neon-high",
                is_gemini=True,
                step_index=2,
            )
            self.assertEqual(len(calls), 1)
            self.assertEqual(r2["session"]["turns_used"], 80)

            # Refresh on step 4 after min_interval_sec, must NOT downgrade rotate_required to warn
            now[0] += 15.0
            r3 = client.query(
                session_id="sess-1",
                backend="opencode",
                model_name="gemini-4-neon-high",
                is_gemini=True,
                step_index=4,
            )
            self.assertEqual(len(calls), 2)
            self.assertEqual(r3["session"]["turns_used"], 82)
            self.assertEqual(r3["session"]["handoff_status"], "rotate_required")

    def test_client_codex_header_and_silent_failure(self) -> None:
        captured = {}

        def failing_fetch(url, headers, timeout_sec):
            captured["url"] = url
            captured["headers"] = headers
            raise RuntimeError("boom")

        client = pirten_status.PirtenStatusClient(fetcher=failing_fetch)
        with mock.patch.dict(os.environ, {"PIRTEN_API_KEY": "local_cfg_val"}, clear=False):
            res = client.query(session_id="codex-abc", backend="codex", model_name="gpt-6.3-astra")
        self.assertIsNone(res)
        self.assertEqual(captured["headers"]["Session-Id"], "codex-abc")
        self.assertEqual(client.last_error, "network_error")

    def test_merge_session_status_policy_takes_stricter(self) -> None:
        local_cp = {
            "hard_max_turns": 100,
            "hard_interrupt_turns": 92,
            "steer_handoff_turns": 80,
            "hard_max_calls": 100,
            "hard_interrupt_calls": 92,
            "steer_handoff_calls": 80,
            "hard_max_context_tokens": 250000,
            "hard_interrupt_context_tokens": 230000,
            "steer_context_tokens": 200000,
        }
        status_data = {
            "warn_pct": 85.0,  # looser than local 80%, must NOT loosen steer_handoff_*
            "limits": {"turns": 90, "calls": 100, "input_tokens": 250000},
            "session": {
                "turns_used": 70,
                "calls_used": 60,
                "input_tokens_used": 180000,
                "handoff_status": "warn",
            },
        }
        t, c, ctx, hs, merged_cp = pirten_status.merge_session_status_policy(
            local_cp,
            status_data,
            assistant_turns=50,
            effective_calls=65,
            context_tokens=150000,
            gw_handoff_status="",
        )
        self.assertEqual(t, 70)
        self.assertEqual(c, 65)
        self.assertEqual(ctx, 180000)
        self.assertEqual(hs, "warn")
        # Local 80% buffer preserved and scaled down against stricter API cap 90 -> 72
        self.assertEqual(merged_cp["hard_max_turns"], 90)
        self.assertEqual(merged_cp["steer_handoff_turns"], 72)
        self.assertEqual(merged_cp["hard_interrupt_turns"], 85)
        # Calls cap stays 100 and steer stays 80 (not loosened to 85)
        self.assertEqual(merged_cp["steer_handoff_calls"], 80)

    def test_telemetry_normalizes_session_status_api_config(self) -> None:
        normalized = telemetry.normalize_settings(
            {
                "session_status_api": {
                    "enabled": False,
                    "endpoint": "https://gateway.local/v1/session/status",
                    "timeout_sec": 2.5,
                    "min_step_interval": 4,
                    "min_interval_sec": 12.0,
                }
            }
        )
        cfg = normalized["session_status_api"]
        self.assertFalse(cfg["enabled"])
        self.assertEqual(cfg["endpoint"], "https://gateway.local/v1/session/status")
        self.assertEqual(cfg["timeout_sec"], 2.5)
        self.assertEqual(cfg["min_step_interval"], 4)
        self.assertEqual(cfg["min_interval_sec"], 12.0)


if __name__ == "__main__":
    unittest.main()
