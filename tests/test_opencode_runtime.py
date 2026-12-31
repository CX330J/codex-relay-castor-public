"""Unit & mock-server E2E tests for native OpenCode (`opencode serve`) runtime driver."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List

MCP_DIR = Path(__file__).resolve().parent.parent / "mcp"
if str(MCP_DIR) not in sys.path:
    sys.path.insert(0, str(MCP_DIR))

import castor_platform
import opencode_runtime
import server


MOCK_OPENCODE_SERVE = r'''
import json, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

state = {"steered": [], "aborted": False, "permissions": [], "sse_ready": threading.Event(), "prompt_received": threading.Event()}

class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def _send_json(self, code, obj):
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path.startswith("/config"):
            self._send_json(200, {"model": "google/gemini-3.5-pro"})
            return
        if self.path.startswith("/session/ses_mock_1/message"):
            self._send_json(200, [{"info": {"role": "assistant"}, "parts": [{"type": "text", "text": "final ok"}]}])
            return
        if self.path.startswith("/session/ses_mock_1"):
            self._send_json(200, {"id": "ses_mock_1"})
            return
        if self.path.startswith("/event"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            state["sse_ready"].set()
            state["prompt_received"].wait(timeout=5)
            events = [
                {"type": "session.status", "properties": {"sessionID": "ses_mock_1", "status": {"type": "busy"}}},
                {"type": "permission.asked", "properties": {"sessionID": "ses_mock_1", "id": "perm_1"}},
                {"type": "message.part.updated", "properties": {"part": {"id": "p_tool", "sessionID": "ses_mock_1", "type": "tool", "tool": "bash", "state": {"status": "running"}}}},
                {"type": "message.part.updated", "properties": {"part": {"id": "p_tool", "sessionID": "ses_mock_1", "type": "tool", "tool": "bash", "state": {"status": "completed"}}}},
                {"type": "message.updated", "properties": {"info": {"id": "msg_1", "sessionID": "ses_mock_1", "role": "assistant", "time": {"completed": 1}, "tokens": {"input": 10000, "output": 300, "reasoning": 120, "cache": {"read": 175000, "write": 0}}}}},
                {"type": "message.part.updated", "properties": {"part": {"id": "p_txt", "sessionID": "ses_mock_1", "type": "text", "text": "{\"status\":\"completed\",\"summary\":\"done\"}"}}},
                {"type": "session.status", "properties": {"sessionID": "ses_mock_1", "status": {"type": "idle"}}},
            ]
            for ev in events:
                chunk = ("data: " + json.dumps(ev) + "\n\n").encode("utf-8")
                self.wfile.write(chunk)
                self.wfile.flush()
                time.sleep(0.02)
            return
        self._send_json(404, {"error": "not found"})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or "0")
        body = json.loads(self.rfile.read(n).decode("utf-8")) if n > 0 else {}
        if self.path.startswith("/session/ses_mock_1/prompt_async"):
            if state["prompt_received"].is_set():
                state["steered"].append(body)
            else:
                state["prompt_received"].set()
            self.send_response(204)
            self.end_headers()
            return
        if self.path.startswith("/session/ses_mock_1/abort"):
            state["aborted"] = True
            self._send_json(200, {"ok": True})
            return
        if self.path.startswith("/permission/"):
            state["permissions"].append(body)
            self._send_json(200, {"ok": True})
            return
        if self.path.startswith("/session"):
            self._send_json(200, {"id": "ses_mock_1"})
            return
        self._send_json(404, {"error": "not found"})

srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
port = srv.server_address[1]
print(f"opencode server listening on http://127.0.0.1:{port}", flush=True)
srv.serve_forever()
'''


def test_split_opencode_model_and_usage_normalization() -> None:
    assert opencode_runtime.split_opencode_model("google/gemini-3.5-pro") == {
        "providerID": "google",
        "modelID": "gemini-3.5-pro",
    }
    assert opencode_runtime.split_opencode_model("bare-model") is None

    u = opencode_runtime._extract_opencode_usage(
        {"input": 5000, "output": 200, "reasoning": 80, "cache": {"read": 120000, "write": 1000}}
    )
    assert u["input_tokens"] == 126000
    assert u["cached_input_tokens"] == 120000
    assert u["output_tokens"] == 200
    assert u["reasoning_output_tokens"] == 80


def test_resolve_cli_backend_routing() -> None:
    assert server.resolve_cli_backend(None, "auto/gpt-6.3-astra") == "codex"
    assert server.resolve_cli_backend("codex", "google/gemini-3.5-pro") == "codex"
    assert server.resolve_cli_backend("opencode", "auto/gpt-6.3-astra") == "opencode"
    assert server.resolve_cli_backend("auto", "google/gemini-3.5-pro") == "opencode"
    assert server.resolve_cli_backend("auto", "gateway/gemini-4-neon") == "opencode"
    assert server.resolve_cli_backend("auto", "auto/gpt-6.3-astra") == "codex"


def test_opencode_client_full_lifecycle_sse_and_live_steer(tmp_path: Path) -> None:
    mock_script = tmp_path / "mock_opencode_serve.py"
    mock_script.write_text(MOCK_OPENCODE_SERVE, encoding="utf-8")

    client = opencode_runtime.OpenCodeAppServerClient(
        cwd=tmp_path,
        command_override=[sys.executable, str(mock_script)],
        low_cpu_mode=False,
    )
    usage_events: List[Dict[str, Any]] = []

    def _on_usage(u_info: Dict[str, Any], turn_id: str) -> Dict[str, Any]:
        usage_events.append(u_info)
        # Trigger a live mid-turn steer when context hits 180K+
        if u_info["last"]["input_tokens"] >= 180000:
            return {"action": "steer", "reason": "180k_handoff", "text": "请立即收敛并写入 HANDOFF.md"}
        return {}

    try:
        client.start(timeout=10.0)
        assert client.base_url.startswith("http://127.0.0.1:")
        cfg = client.read_config(cwd=tmp_path)
        assert cfg["backend"] == "opencode"
        assert cfg["config"]["model"] == "google/gemini-3.5-pro"

        th = client.start_thread(cwd=tmp_path, model="google/gemini-3.5-pro", developer_instructions="sys")
        sid = th["thread"]["id"]
        assert sid == "ses_mock_1"

        res = client.run_turn(
            thread_id=sid,
            prompt_text="Implement feature",
            cwd=tmp_path,
            model="google/gemini-3.5-pro",
            effort="high",
            on_token_usage=_on_usage,
            events_path=tmp_path / "events.jsonl",
        )
        assert res.status == "completed"
        assert res.assistant_turns_delta == 1
        assert res.last_context_input_tokens == 185000
        assert res.tool_calls_started == 1
        assert res.tool_calls_completed == 1
        assert res.steered is True
        assert res.steer_reason == "180k_handoff"
        assert '"status":"completed"' in res.last_agent_message
        assert len(usage_events) == 1
    finally:
        client.close()


def test_normalize_opencode_model_and_locked_variant(monkeypatch):
    # Without env overrides, arbitrary <provider>/<model> passes through unchanged.
    monkeypatch.delenv("OPENCODE_NATIVE_GEMINI_PROVIDER", raising=False)
    monkeypatch.delenv("OPENCODE_COMPAT_PROVIDER_PREFIX", raising=False)
    assert opencode_runtime.normalize_opencode_model("custom-gw/custom-gemini/gemini-4-neon-high") == (
        "custom-gw/custom-gemini/gemini-4-neon-high"
    )
    assert opencode_runtime.split_opencode_model("custom-gw-gemini/custom-gemini/gemini-4-neon-high") == {
        "providerID": "custom-gw-gemini",
        "modelID": "custom-gemini/gemini-4-neon-high",
    }

    # With env overrides, legacy compat prefix and bare Gemini aliases remap to the native provider.
    monkeypatch.setenv("OPENCODE_NATIVE_GEMINI_PROVIDER", "gw-gemini")
    monkeypatch.setenv("OPENCODE_COMPAT_PROVIDER_PREFIX", "gw")
    assert opencode_runtime.normalize_opencode_model("gw/custom-gemini/gemini-4-neon-high") == (
        "gw-gemini/custom-gemini/gemini-4-neon-high"
    )
    assert opencode_runtime.normalize_opencode_model("custom-gemini/gemini-4-neon") == (
        "gw-gemini/custom-gemini/gemini-4-neon"
    )
    assert opencode_runtime.split_opencode_model("gw/custom-gemini/gemini-4-neon-high") == {
        "providerID": "gw-gemini",
        "modelID": "custom-gemini/gemini-4-neon-high",
    }
    assert opencode_runtime.LOCKED_OPENCODE_VARIANT == "high"


def test_opencode_client_matches_codex_client_contract():
    import inspect
    import codex_runtime

    for method_name in (
        "start",
        "read_config",
        "thread_start",
        "thread_resume",
        "turn_steer",
        "turn_interrupt",
        "run_turn",
        "close",
    ):
        assert hasattr(opencode_runtime.OpenCodeAppServerClient, method_name), f"Missing {method_name}"
        codex_params = set(inspect.signature(getattr(codex_runtime.CodexAppServerClient, method_name)).parameters)
        oc_sig = inspect.signature(getattr(opencode_runtime.OpenCodeAppServerClient, method_name))
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in oc_sig.parameters.values())
        if not has_varkw:
            missing = codex_params - set(oc_sig.parameters)
            assert not missing, f"{method_name} missing params: {missing}"


MOCK_OPENCODE_EDGE_CASES = r'''
import json, sys, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

mode = sys.argv[1] if len(sys.argv) > 1 else "burst_and_steer"
state = {"steered": [], "prompt_received": threading.Event()}

class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def _send_json(self, code, obj):
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path.startswith("/last_steer"):
            self._send_json(200, {"steered": state["steered"]})
            return
        if self.path.startswith("/event"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            state["prompt_received"].wait(timeout=5)
            if mode == "error_then_idle":
                events = [
                    {"type": "session.status", "properties": {"sessionID": "ses_edge_1", "status": {"type": "busy"}}},
                    {"type": "message.updated", "properties": {"info": {"id": "msg_err", "sessionID": "ses_edge_1", "role": "assistant", "error": {"message": "HTTP 400 invalid argument"}}}},
                    {"type": "session.status", "properties": {"sessionID": "ses_edge_1", "status": {"type": "idle"}}},
                ]
            else:
                # Emit ALL events in ONE write() call to test BufferedReader non-deadlock + out-of-order part before message.updated
                events = [
                    {"type": "session.status", "properties": {"sessionID": "ses_edge_1", "status": {"type": "busy"}}},
                    {"type": "message.updated", "properties": {"info": {"id": "msg_user", "sessionID": "ses_edge_1", "role": "user"}}},
                    {"type": "message.part.updated", "properties": {"part": {"id": "p_user", "messageID": "msg_user", "sessionID": "ses_edge_1", "type": "text", "text": "USER_ECHO_IGNORE"}}},
                    {"type": "message.part.updated", "properties": {"part": {"id": "p_early", "messageID": "msg_asst", "sessionID": "ses_edge_1", "type": "text", "text": "EARLY_ASSISTANT_TEXT"}}},
                    {"type": "message.updated", "properties": {"info": {"id": "msg_asst", "sessionID": "ses_edge_1", "role": "assistant", "time": {"completed": 1}, "tokens": {"input": 182000, "output": 100, "reasoning": 50, "cache": {"read": 0, "write": 0}}}}},
                    {"type": "session.status", "properties": {"sessionID": "ses_edge_1", "status": {"type": "idle"}}},
                ]
            blob = "".join("data: " + json.dumps(ev) + "\n\n" for ev in events).encode("utf-8")
            self.wfile.write(blob)
            self.wfile.flush()
            return
        self._send_json(404, {"error": "not found"})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or "0")
        body = json.loads(self.rfile.read(n).decode("utf-8")) if n > 0 else {}
        if self.path.startswith("/session/ses_edge_1/prompt_async"):
            if state["prompt_received"].is_set():
                state["steered"].append(body)
            else:
                state["prompt_received"].set()
            self.send_response(204)
            self.end_headers()
            return
        if self.path.startswith("/session"):
            self._send_json(200, {"id": "ses_edge_1"})
            return
        self._send_json(404, {"error": "not found"})

srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
print(f"opencode server listening on http://127.0.0.1:{srv.server_address[1]}", flush=True)
srv.serve_forever()
'''


def test_opencode_burst_sse_out_of_order_text_and_steer_preserves_variant(tmp_path: Path) -> None:
    mock_script = tmp_path / "mock_oc_edge.py"
    mock_script.write_text(MOCK_OPENCODE_EDGE_CASES, encoding="utf-8")

    client = opencode_runtime.OpenCodeAppServerClient(
        cwd=tmp_path,
        command_override=[sys.executable, str(mock_script), "burst_and_steer"],
        low_cpu_mode=False,
    )
    try:
        client.start(timeout=10.0)
        th = client.thread_start(
            cwd=tmp_path,
            model="gateway-gemini/custom-gemini/gemini-4-neon-high",
            developer_instructions="SYS_LOCK",
        )
        sid = th["thread"]["id"]
        res = client.run_turn(
            thread_id=sid,
            prompt_text="Check burst",
            cwd=tmp_path,
            model="gateway-gemini/custom-gemini/gemini-4-neon-high",
            on_token_usage=lambda u, tid: {"action": "steer", "reason": "180k", "text": "wrap up"},
        )
        assert res.status == "completed"
        assert res.last_agent_message == "EARLY_ASSISTANT_TEXT"
        assert res.steered is True
        steered_info = client._http_json("GET", "/last_steer")
        assert len(steered_info["steered"]) == 1
        steer_payload = steered_info["steered"][0]
        assert steer_payload["variant"] == "high"
        assert steer_payload["model"] == {"providerID": "gateway-gemini", "modelID": "custom-gemini/gemini-4-neon-high"}
        assert steer_payload["system"] == "SYS_LOCK"
    finally:
        client.close()


def test_opencode_message_error_then_idle_marks_failed(tmp_path: Path) -> None:
    mock_script = tmp_path / "mock_oc_edge_err.py"
    mock_script.write_text(MOCK_OPENCODE_EDGE_CASES, encoding="utf-8")

    client = opencode_runtime.OpenCodeAppServerClient(
        cwd=tmp_path,
        command_override=[sys.executable, str(mock_script), "error_then_idle"],
        low_cpu_mode=False,
    )
    try:
        client.start(timeout=10.0)
        th = client.thread_start(cwd=tmp_path, model="gateway-gemini/custom-gemini/gemini-4-neon-high")
        res = client.run_turn(
            thread_id=th["thread"]["id"],
            prompt_text="Trigger error",
            cwd=tmp_path,
            model="gateway-gemini/custom-gemini/gemini-4-neon-high",
        )
        assert res.status == "failed"
        assert "HTTP 400" in res.error_message
    finally:
        client.close()
