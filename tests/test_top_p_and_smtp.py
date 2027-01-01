"""Tests for passive Top-P (0.98 vs 1.0) monitoring, WebSocket sniffing, stop-loss quarantine, and SMTP alerts."""

from __future__ import annotations

import gzip
import http.client
import http.server
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
MCP_DIR = TESTS_DIR.parent / "mcp"
sys.path.insert(0, str(MCP_DIR))

import relay_engine
import smtp_notifier
import telemetry
import top_p_monitor


def _build_ws_server_text_frame(text: str) -> bytes:
    payload = text.encode("utf-8")
    n = len(payload)
    if n < 126:
        header = bytes([0x81, n])
    elif n < 65536:
        header = bytes([0x81, 126]) + struct.pack("!H", n)
    else:
        header = bytes([0x81, 127]) + struct.pack("!Q", n)
    return header + payload


class _FakeSMTP:
    sent_messages = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.logged_in = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def ehlo(self):
        pass

    def starttls(self, context=None):
        pass

    def login(self, user, password):
        self.logged_in = (user, bool(password))

    def send_message(self, msg):
        _FakeSMTP.sent_messages.append(
            {
                "host": self.kwargs.get("host"),
                "port": self.kwargs.get("port"),
                "subject": str(msg["Subject"]),
                "to": str(msg["To"]),
                "body": msg.get_content(),
            }
        )


class TopPAndSMTPTests(unittest.TestCase):
    def test_parse_sse_gzip_and_truncated_fallback(self) -> None:
        sse = (
            "event: response.created\n"
            'data: {"type":"response.created","response":{"id":"resp_test_001","model":"demo-model","top_p":0.98,"temperature":1.0,"safety_buffering":false}}\n\n'
        ).encode("utf-8")
        gz = gzip.compress(sse)
        parsed = top_p_monitor.parse_sse_top_p(gz, "gzip")
        self.assertEqual(parsed["top_p"], 0.98)
        self.assertEqual(parsed["id"], "resp_test_001")
        self.assertIs(parsed["safety_buffering"], False)

        # Truncated JSON fallback regex
        truncated = b'data: {"type":"response.created","response":{"id":"resp_trunc_99","top_p":0.98,"safety_buffering":true,"huge":"' + b"x" * 200
        parsed_trunc = top_p_monitor.parse_sse_top_p(truncated, "")
        self.assertEqual(parsed_trunc["top_p"], 0.98)
        self.assertIs(parsed_trunc["safety_buffering"], True)

    def test_websocket_frame_sniffer(self) -> None:
        observed = []
        sniffer = top_p_monitor.WebSocketFrameSniffer(lambda item: observed.append(item))
        frame1 = _build_ws_server_text_frame(
            json.dumps({"type": "response.created", "response": {"id": "resp_ws_1", "top_p": 1.0, "model": "m1"}})
        )
        frame2 = _build_ws_server_text_frame(
            json.dumps({"type": "response.created", "response": {"id": "resp_ws_2", "top_p": 0.98, "model": "m1"}})
        )
        # Feed split across chunk boundaries
        raw = frame1 + frame2
        sniffer.feed(raw[:17])
        sniffer.feed(raw[17:55])
        sniffer.feed(raw[55:])
        self.assertEqual(len(observed), 2)
        self.assertEqual(observed[0]["top_p"], 1.0)
        self.assertEqual(observed[1]["top_p"], 0.98)

    def test_passive_proxy_http_sse_and_redaction(self) -> None:
        captured_upstream_paths = []

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                captured_upstream_paths.append(self.path)
                length = int(self.headers.get("Content-Length") or 0)
                _ = self.rfile.read(length) if length else b""
                body = (
                    'data: {"type":"response.created","response":{"id":"resp_live_98","model":"astra","top_p":0.98,"safety_buffering":false}}\n\n'
                    'data: [DONE]\n\n'
                ).encode("utf-8")
                gz = gzip.compress(body)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Encoding", "gzip")
                self.send_header("x-openai-request-id", "req_example_1")
                self.send_header("Content-Length", str(len(gz)))
                self.end_headers()
                self.wfile.write(gz)

            def log_message(self, fmt, *args):
                pass

        upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        up_port = upstream.server_address[1]
        up_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        up_thread.start()

        with tempfile.TemporaryDirectory() as tmp:
            state_root = Path(tmp)
            proxy = top_p_monitor.PassiveTopPProxy(f"http://127.0.0.1:{up_port}/v1", state_root)
            port = proxy.start()
            try:
                base_url = proxy.build_task_base_url("task-alpha")
                # Send POST to <base_url>/responses
                rel_path = base_url.split(f"127.0.0.1:{port}", 1)[1] + "/responses"
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                req_body = json.dumps({"model": "astra", "prompt_cache_key": "cache-key-001", "reasoning": {"effort": "xhigh"}}).encode()
                conn.request(
                    "POST",
                    rel_path,
                    body=req_body,
                    headers={
                        "Content-Type": "application/json",
                        "x-client-request-id": "cid-001",
                        "X-Custom-Placeholder": "example_placeholder",
                    },
                )
                resp = conn.getresponse()
                raw_resp = resp.read()
                conn.close()
                self.assertEqual(resp.status, 200)
                self.assertIn(b"resp_live_98", gzip.decompress(raw_resp))
                # Upstream must see stripped clean path `/v1/responses`
                self.assertEqual(captured_upstream_paths, ["/v1/responses"])

                sig = proxy.get_task_signal("task-alpha", top_p_threshold=0.999)
                self.assertTrue(sig["observed"])
                self.assertTrue(sig["degraded"])
                self.assertEqual(sig["min_top_p"], 0.98)

                degraded_txt = (state_root / "degraded_tids.txt").read_text(encoding="utf-8")
                self.assertIn("task-alpha", degraded_txt)
                self.assertIn("cid-001", degraded_txt)
                tel_txt = (state_root / "top_p_telemetry.jsonl").read_text(encoding="utf-8")
                self.assertIn('"top_p":0.98', tel_txt)
            finally:
                proxy.stop()
                upstream.shutdown()
                upstream.server_close()

    def test_passive_proxy_websocket_tunnel_sniffing(self) -> None:
        received_path = []

        def _fake_ws_server(srv_sock: socket.socket):
            conn, _ = srv_sock.accept()
            with conn:
                data = conn.recv(4096).decode("latin-1", errors="replace")
                first_line = data.splitlines()[0] if data else ""
                received_path.append(first_line)
                conn.sendall(
                    b"HTTP/1.1 101 Switching Protocols\r\n"
                    b"Upgrade: websocket\r\n"
                    b"Connection: Upgrade\r\n"
                    b"Sec-WebSocket-Accept: example_accept\r\n\r\n"
                )
                frame = _build_ws_server_text_frame(
                    json.dumps({"type": "response.created", "response": {"id": "resp_ws_98", "top_p": 0.98, "model": "astra"}})
                )
                conn.sendall(frame)
                try:
                    conn.recv(1024)
                except OSError:
                    pass

        ws_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        ws_srv.bind(("127.0.0.1", 0))
        ws_srv.listen(2)
        ws_port = ws_srv.getsockname()[1]
        th = threading.Thread(target=_fake_ws_server, args=(ws_srv,), daemon=True)
        th.start()

        with tempfile.TemporaryDirectory() as tmp:
            state_root = Path(tmp)
            proxy = top_p_monitor.PassiveTopPProxy(f"http://127.0.0.1:{ws_port}/v1", state_root)
            port = proxy.start()
            try:
                cli = socket.create_connection(("127.0.0.1", port), timeout=5)
                with cli:
                    cli.sendall(
                        b"GET /__relay_tid/ws-task-1/v1/responses HTTP/1.1\r\n"
                        b"Host: 127.0.0.1\r\n"
                        b"Upgrade: websocket\r\n"
                        b"Connection: Upgrade\r\n"
                        b"Sec-WebSocket-Key: example_key_placeholder\r\n"
                        b"Sec-WebSocket-Version: 13\r\n\r\n"
                    )
                    cli.settimeout(3.0)
                    chunks = b""
                    while b"resp_ws_98" not in chunks:
                        part = cli.recv(4096)
                        if not part:
                            break
                        chunks += part
                self.assertIn(b"101 Switching Protocols", chunks)
                self.assertTrue(received_path and received_path[0].startswith("GET /v1/responses "))

                sig = proxy.get_task_signal("ws-task-1", top_p_threshold=0.999)
                self.assertTrue(sig["observed"])
                self.assertTrue(sig["degraded"])
                self.assertEqual(sig["min_top_p"], 0.98)
                self.assertEqual(sig["transport"], "responses_websocket")
            finally:
                proxy.stop()
                ws_srv.close()

    def test_consecutive_degradation_streak_and_smtp_alert(self) -> None:
        _FakeSMTP.sent_messages = []
        with tempfile.TemporaryDirectory() as tmp:
            state_root = Path(tmp)
            settings = telemetry.save_settings(
                state_root,
                {
                    "degradation": {
                        "consecutive_alert_threshold": 3,
                        "alert_cooldown_minutes": 30,
                        "smtp": {
                            "enabled": True,
                            "host": "smtp.example.local",
                            "port": 465,
                            "security": "ssl",
                            "username": "alert@example.local",
                            "password": "example_placeholder_pw",
                            "from_addr": "alert@example.local",
                            "to_addrs": ["owner@example.local"],
                        },
                    }
                },
            )
            # Redaction must hide password
            safe = telemetry.redact_settings_for_display(settings)
            self.assertEqual(safe["degradation"]["smtp"]["password"], "")
            self.assertTrue(safe["degradation"]["smtp"]["password_configured"])

            for idx in (1, 2):
                res = smtp_notifier.record_task_degradation_outcome(
                    state_root=state_root,
                    settings=settings,
                    task_id=f"deg-{idx}",
                    model="relay/model-example",
                    provider_name="relay-provider",
                    degraded=True,
                    observed=True,
                    min_top_p=0.98,
                    avg_reasoning_tokens=30.0,
                    worktree_branch=f"relay/deg-{idx}",
                    smtp_factory=lambda **kw: _FakeSMTP(**kw),
                )
                self.assertEqual(res["consecutive_degraded_count"], idx)
                self.assertFalse(res["alert_sent"])

            # 3rd consecutive hit triggers SMTP email!
            res3 = smtp_notifier.record_task_degradation_outcome(
                state_root=state_root,
                settings=settings,
                task_id="deg-3",
                model="relay/model-example",
                provider_name="relay-provider",
                degraded=True,
                observed=True,
                min_top_p=0.98,
                avg_reasoning_tokens=12.0,
                worktree_branch="relay/deg-3",
                smtp_factory=lambda **kw: _FakeSMTP(**kw),
            )
            self.assertEqual(res3["consecutive_degraded_count"], 3)
            self.assertTrue(res3["alert_sent"])
            self.assertEqual(len(_FakeSMTP.sent_messages), 1)
            self.assertIn("连续 3 次", _FakeSMTP.sent_messages[0]["subject"])

            # 4th within cooldown must NOT spam another email
            res4 = smtp_notifier.record_task_degradation_outcome(
                state_root=state_root,
                settings=settings,
                task_id="deg-4",
                model="relay/model-example",
                provider_name="relay-provider",
                degraded=True,
                observed=True,
                min_top_p=0.98,
                avg_reasoning_tokens=10.0,
                worktree_branch="relay/deg-4",
                smtp_factory=lambda **kw: _FakeSMTP(**kw),
            )
            self.assertEqual(res4["consecutive_degraded_count"], 4)
            self.assertFalse(res4["alert_sent"])
            self.assertEqual(len(_FakeSMTP.sent_messages), 1)

            # Healthy session resets consecutive counter to 0
            res_ok = smtp_notifier.record_task_degradation_outcome(
                state_root=state_root,
                settings=settings,
                task_id="ok-1",
                model="relay/model-example",
                provider_name="relay-provider",
                degraded=False,
                observed=True,
                min_top_p=1.0,
                avg_reasoning_tokens=450.0,
                worktree_branch="relay/ok-1",
                smtp_factory=lambda **kw: _FakeSMTP(**kw),
            )
            self.assertEqual(res_ok["consecutive_degraded_count"], 0)

    def test_evaluate_session_quarantines_degraded_session(self) -> None:
        settings = telemetry.normalize_settings({"degradation": {"on_degraded_action": "pause_and_review", "max_review_rounds": 3}})
        state, cont = relay_engine.evaluate_session_state(
            provider_info={"active": True, "mode": "force_on", "matched_keyword": "force_on"},
            settings=settings,
            metrics={"user_turns": 2, "assistant_turns": 24, "context_input_tokens": 55000},
            report={"status": "partial", "next_steps": ["check edge cases"]},
            status="completed",
            error_text="",
            task_id="deg-session-1",
            chain_id="chain-deg-1",
            chain_segment=1,
            effective_workdir=Path("/tmp/wt-deg-1"),
            worktree_info={"enabled": True, "branch": "relay/deg-session-1", "base_commit": "abc1234", "repo_root": "/tmp/repo"},
            inherited_model="relay/model-example",
            inherited_effort="xhigh",
            inherited_service_tier="fast",
            degradation_info={"degraded": True, "quarantined": True, "min_top_p": 0.98, "threshold": 0.999},
            requested_workdir=Path("/tmp/repo"),
        )
        self.assertFalse(state["merge_policy"]["allow_merge_to_main"])
        self.assertTrue(state["merge_policy"]["quarantined"])
        self.assertTrue(state["compliance"]["resume_blocked"])
        self.assertEqual(cont["recommended_action"], "degraded_quarantine_review")
        self.assertTrue(cont["merge_blocked"])
        self.assertEqual(cont["next_tool"], "relay_dispatch")
        self.assertEqual(cont["second_round_review_call_params"]["permission_mode"], "read_only")
        self.assertEqual(cont["second_round_review_call_params"]["degraded_review_round"], 1)
        self.assertEqual(cont["second_round_review_call_params"]["review_source_task_id"], "deg-session-1")
        self.assertEqual(cont["fresh_verify_call_params"]["base_ref"], "abc1234")

    def test_websocket_frame_sniffer_permessage_deflate_rsv1(self) -> None:
        import zlib

        observed = []
        sniffer = top_p_monitor.WebSocketFrameSniffer(lambda item: observed.append(item))
        raw_json = json.dumps(
            {"type": "response.created", "response": {"id": "resp_ws_pmce", "top_p": 0.98, "model": "astra"}}
        ).encode("utf-8")
        comp = zlib.compressobj(zlib.Z_DEFAULT_COMPRESSION, zlib.DEFLATED, -zlib.MAX_WBITS)
        compressed = comp.compress(raw_json) + comp.flush(zlib.Z_SYNC_FLUSH)
        # RFC 7692 strips trailing 0x00 0x00 0xff 0xff
        if compressed.endswith(b"\x00\x00\xff\xff"):
            compressed = compressed[:-4]
        n = len(compressed)
        # FIN=1 (0x80) | RSV1=1 (0x40) | opcode=1 (0x01) => 0xC1
        if n < 126:
            header = bytes([0xC1, n])
        else:
            header = bytes([0xC1, 126]) + struct.pack("!H", n)
        sniffer.feed(header + compressed)
        self.assertEqual(len(observed), 1)
        self.assertEqual(observed[0]["top_p"], 0.98)
        self.assertEqual(observed[0]["id"], "resp_ws_pmce")

    def test_multi_round_degraded_review_limit_and_quarantine_archive(self) -> None:
        settings = telemetry.normalize_settings({"degradation": {"on_degraded_action": "pause_and_review", "max_review_rounds": 3}})
        self.assertEqual(settings["degradation"]["max_review_rounds"], 3)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_root = root / "state"
            wt_dir = root / "wt-src"
            wt_dir.mkdir(parents=True, exist_ok=True)
            (wt_dir / "DEGRADED_REVIEW.md").write_text("# 风险摘要\n- 疑似降智\n", encoding="utf-8")

            history = []
            source_tid = "src-task-001"
            for r in range(0, 3):
                tid = source_tid if r == 0 else f"rev-r{r}"
                _, cont = relay_engine.evaluate_session_state(
                    provider_info={"active": True, "mode": "force_on", "matched_keyword": "force_on"},
                    settings=settings,
                    metrics={"user_turns": 2, "assistant_turns": 22, "context_input_tokens": 42000},
                    report={"status": "partial"},
                    status="completed",
                    error_text="",
                    task_id=tid,
                    chain_id="chain-src-001",
                    chain_segment=1,
                    effective_workdir=wt_dir,
                    worktree_info={"enabled": True, "branch": "relay/src-task-001", "base_commit": "deadbeef", "repo_root": str(root)},
                    inherited_model="relay/model-example",
                    inherited_effort="xhigh",
                    inherited_service_tier="fast",
                    degradation_info={"degraded": True, "quarantined": True, "min_top_p": 0.98, "threshold": 0.999},
                    requested_workdir=root,
                    degraded_review_round=r,
                    review_source_task_id=source_tid,
                    review_history=history,
                )
                self.assertEqual(cont["recommended_action"], "degraded_quarantine_review")
                self.assertEqual(cont["next_call_params"]["degraded_review_round"], r + 1)
                self.assertEqual(cont["next_call_params"]["review_source_task_id"], source_tid)
                history = cont["next_call_params"]["review_history"]

            # Round 3 (max reached): must archive to quarantine dir, stop dispatching, and report to AGY
            history_round3 = history + [
                {"review_round": 3, "task_id": "rev-r3", "min_top_p": 0.98, "user_turns": 2, "assistant_turns": 23, "status": "completed"}
            ]
            archive = relay_engine.archive_degraded_quarantine(
                state_root=state_root,
                source_task_id=source_tid,
                latest_task_id="rev-r3",
                chain_id="chain-src-001",
                review_round=3,
                max_review_rounds=3,
                limit_reached=True,
                effective_workdir=wt_dir,
                worktree_info={"enabled": True, "branch": "relay/src-task-001", "base_commit": "deadbeef", "path": str(wt_dir)},
                degradation_info={"min_top_p": 0.98, "threshold": 0.999},
                review_history=history_round3,
            )
            self.assertTrue(Path(archive["manifest_file"]).is_file())
            self.assertTrue(Path(archive["report_file"]).is_file())
            self.assertTrue((Path(archive["quarantine_dir"]) / "DEGRADED_REVIEW.md").is_file())

            state3, cont3 = relay_engine.evaluate_session_state(
                provider_info={"active": True, "mode": "force_on", "matched_keyword": "force_on"},
                settings=settings,
                metrics={"user_turns": 2, "assistant_turns": 23, "context_input_tokens": 45000},
                report={"status": "partial"},
                status="completed",
                error_text="",
                task_id="rev-r3",
                chain_id="chain-src-001",
                chain_segment=1,
                effective_workdir=wt_dir,
                worktree_info={"enabled": True, "branch": "relay/src-task-001", "base_commit": "deadbeef", "repo_root": str(root)},
                inherited_model="relay/model-example",
                inherited_effort="xhigh",
                inherited_service_tier="fast",
                degradation_info={"degraded": True, "quarantined": True, "min_top_p": 0.98, "threshold": 0.999},
                requested_workdir=root,
                degraded_review_round=3,
                review_source_task_id=source_tid,
                review_history=history,
                quarantine_archive=archive,
            )
            self.assertTrue(state3["degradation"]["review_limit_reached"])
            self.assertEqual(cont3["recommended_action"], "degraded_review_limit_reached")
            self.assertIsNone(cont3["next_tool"])
            self.assertIsNone(cont3["next_call_params"])
            self.assertTrue(cont3["report_to_agy"])
            self.assertTrue(cont3["merge_blocked"])
            self.assertTrue(cont3["quarantined"])
            self.assertEqual(cont3["quarantine_dir"], archive["quarantine_dir"])
            self.assertEqual(cont3["agy_report"]["review_rounds_completed"], 3)
            self.assertEqual(len(cont3["agy_report"]["review_history"]), 4)

    def test_sse_takes_min_top_p_and_strips_query_string(self) -> None:
        sse = (
            'data: {"type":"response.created","response":{"id":"resp_1","top_p":1.0}}\n\n'
            'data: {"type":"response.completed","response":{"id":"resp_1","top_p":0.98}}\n\n'
        ).encode("utf-8")
        parsed = top_p_monitor.parse_sse_top_p(sse, "")
        self.assertEqual(parsed["top_p"], 0.98)

        with tempfile.TemporaryDirectory() as tmp:
            state_root = Path(tmp)
            proxy = top_p_monitor.PassiveTopPProxy("https://example.invalid/v1", state_root)
            proxy.record_observation(
                task_id="task-q",
                path="/v1/responses?key=example_placeholder",
                status=200,
                dur_s=0.1,
                transport="http_sse",
                req_meta={},
                resp_headers={},
                extracted={"top_p": 0.98},
            )
            tel_txt = (state_root / "top_p_telemetry.jsonl").read_text(encoding="utf-8")
            self.assertIn('"/v1/responses"', tel_txt)
            self.assertNotIn("example_placeholder", tel_txt)

    def test_unobserved_quarantine_review_cannot_lift_quarantine(self) -> None:
        settings = telemetry.normalize_settings({"degradation": {"on_degraded_action": "pause_and_review", "max_review_rounds": 3}})
        state, cont = relay_engine.evaluate_session_state(
            provider_info={"active": True, "mode": "force_on", "matched_keyword": "force_on"},
            settings=settings,
            metrics={"user_turns": 2, "assistant_turns": 22, "context_input_tokens": 30000},
            report={"status": "completed"},
            status="completed",
            error_text="",
            task_id="rev-unobs-3",
            chain_id="chain-unobs",
            chain_segment=1,
            effective_workdir=Path("/tmp/wt-unobs"),
            worktree_info={"enabled": True, "branch": "relay/src-unobs", "base_commit": "abc1234", "repo_root": "/tmp/repo"},
            inherited_model="relay/model-example",
            inherited_effort="xhigh",
            inherited_service_tier="fast",
            degradation_info={"degraded": False, "observed": False, "quarantined": False, "min_top_p": None, "threshold": 0.999},
            requested_workdir=Path("/tmp/repo"),
            degraded_review_round=3,
            review_source_task_id="src-unobs",
            review_history=[{"review_round": 0, "task_id": "src-unobs", "min_top_p": 0.98}],
        )
        self.assertFalse(state["merge_policy"]["allow_merge_to_main"])
        self.assertTrue(state["merge_policy"]["quarantined"])
        self.assertEqual(state["merge_policy"]["reason"], "unobserved_review_remains_quarantined")
        self.assertEqual(cont["recommended_action"], "degraded_review_limit_reached")
        self.assertIsNone(cont["next_tool"])
        self.assertTrue(cont["report_to_agy"])

    def test_default_reject_and_restart_30_turns_8_retries_and_force_cleanup(self) -> None:
        settings = telemetry.normalize_settings(None)
        deg_cfg = settings["degradation"]
        self.assertEqual(deg_cfg["on_degraded_action"], "reject_and_restart")
        self.assertEqual(deg_cfg["pause_min_turns"], 40)
        self.assertEqual(deg_cfg["pause_max_turns"], 50)
        self.assertTrue(deg_cfg["auto_restart_immediately"])
        self.assertEqual(deg_cfg["max_review_rounds"], 8)

        source_tid = "orig-task-reject"
        history = []
        for r in range(0, 8):
            tid = source_tid if r == 0 else f"retry-r{r}"
            state, cont = relay_engine.evaluate_session_state(
                provider_info={"active": True, "mode": "force_on", "matched_keyword": "force_on"},
                settings=settings,
                metrics={"user_turns": 1, "assistant_turns": 30, "context_input_tokens": 60000},
                report={"status": "partial"},
                status="interrupted",
                error_text="",
                task_id=tid,
                chain_id="chain-rej",
                chain_segment=1,
                effective_workdir=Path("/tmp/wt-dirty"),
                worktree_info={"enabled": True, "branch": f"relay/{tid}", "base_commit": "abc1234", "repo_root": "/tmp/repo"},
                inherited_model="relay/model-example",
                inherited_effort="xhigh",
                inherited_service_tier="fast",
                degradation_info={"degraded": True, "observed": True, "min_top_p": 0.98, "threshold": 0.999},
                requested_workdir=Path("/tmp/repo"),
                degraded_review_round=r,
                review_source_task_id=source_tid,
                review_history=history,
                original_spec="实现完整模块并通过全部单测",
            )
            self.assertFalse(state["merge_policy"]["allow_merge_to_main"])
            self.assertTrue(state["merge_policy"]["rejected"])
            self.assertEqual(cont["recommended_action"], "degraded_reject_and_restart")
            self.assertEqual(cont["next_tool"], "relay_dispatch")
            self.assertTrue(cont["next_call_params"]["use_worktree"])
            self.assertEqual(cont["next_call_params"]["workdir"], str(Path("/tmp/repo")))
            # Restart spec must preserve 100% of original prompt while using fresh framing (never verbatim duplicate or leaking degradation words)
            restart_spec = cont["next_call_params"]["spec"]
            self.assertIn("实现完整模块并通过全部单测", restart_spec)
            self.assertNotEqual(restart_spec, "实现完整模块并通过全部单测")
            for forbidden in ("降智", "top_p", "止损", "打回重开", "秒级重开", "DEGRADED_REVIEW"):
                self.assertNotIn(forbidden, restart_spec)
                self.assertNotIn(forbidden, cont["next_call_params"]["title"])
            self.assertEqual(cont["next_call_params"]["degraded_review_round"], r + 1)
            self.assertEqual(cont["next_call_params"]["review_source_task_id"], source_tid)
            history = cont["next_call_params"]["review_history"]

        state_lim, cont_lim = relay_engine.evaluate_session_state(
            provider_info={"active": True, "mode": "force_on", "matched_keyword": "force_on"},
            settings=settings,
            metrics={"user_turns": 1, "assistant_turns": 30, "context_input_tokens": 60000},
            report={"status": "partial"},
            status="interrupted",
            error_text="",
            task_id="retry-r8",
            chain_id="chain-rej",
            chain_segment=1,
            effective_workdir=Path("/tmp/wt-dirty-8"),
            worktree_info={"enabled": True, "branch": "relay/retry-r8", "base_commit": "abc1234", "repo_root": "/tmp/repo"},
            inherited_model="relay/model-example",
            inherited_effort="xhigh",
            inherited_service_tier="fast",
            degradation_info={"degraded": True, "observed": True, "min_top_p": 0.98, "threshold": 0.999},
            requested_workdir=Path("/tmp/repo"),
            degraded_review_round=8,
            review_source_task_id=source_tid,
            review_history=history,
            original_spec="实现完整模块并通过全部单测",
        )
        self.assertFalse(state_lim["merge_policy"]["allow_merge_to_main"])
        self.assertEqual(cont_lim["recommended_action"], "degraded_retry_limit_reached")
        self.assertIsNone(cont_lim["next_tool"])
        self.assertTrue(cont_lim["report_to_agy"])

        # When server already spawned the replacement task immediately on detection,
        # evaluate_session_state returns degraded_auto_restarted with next_tool=None (no duplicate!).
        state_imm, cont_imm = relay_engine.evaluate_session_state(
            provider_info={"active": True, "mode": "force_on", "matched_keyword": "force_on"},
            settings=settings,
            metrics={"user_turns": 1, "assistant_turns": 25, "context_input_tokens": 50000},
            report={"status": "partial"},
            status="completed",
            error_text="",
            task_id="orig-imm",
            chain_id="chain-imm",
            chain_segment=1,
            effective_workdir=Path("/tmp/wt-imm"),
            worktree_info={"enabled": True, "branch": "relay/orig-imm", "base_commit": "abc1234", "repo_root": "/tmp/repo"},
            inherited_model="relay/model-example",
            inherited_effort="xhigh",
            inherited_service_tier="fast",
            degradation_info={
                "degraded": True,
                "observed": True,
                "min_top_p": 0.98,
                "threshold": 0.999,
                "auto_restarted_task_id": "orig-imm-r1-abcd",
            },
            requested_workdir=Path("/tmp/repo"),
            degraded_review_round=0,
            review_source_task_id="orig-imm",
            original_spec="实现完整模块并通过全部单测",
        )
        self.assertFalse(state_imm["merge_policy"]["allow_merge_to_main"])
        self.assertEqual(cont_imm["recommended_action"], "degraded_auto_restarted")
        self.assertEqual(cont_imm["auto_restarted_task_id"], "orig-imm-r1-abcd")
        self.assertIsNone(cont_imm["next_tool"])

        # Force cleanup removes even dirty/unpushed rejected degraded worktrees
        import subprocess
        import worktree_manager

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            state_root = root / "state"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.local"], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True, capture_output=True)
            (repo / "README.md").write_text("hi\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)

            wt_dir, wt_info = worktree_manager.create_managed_worktree(
                workdir=repo, worktrees_root=state_root / "worktrees", task_id="t-deg-dirty"
            )
            (wt_dir / "bad.txt").write_text("degraded\n", encoding="utf-8")
            tdir = state_root / "tasks" / "t-deg-dirty"
            meta = {"task_id": "t-deg-dirty", "status": "interrupted", "worktree": wt_info, "degradation": {"degraded": True, "rejected": True}}
            telemetry.write_meta(tdir / "meta.json", meta)

            res = worktree_manager.maybe_auto_cleanup_after_task(
                state_root=state_root,
                task_id="t-deg-dirty",
                meta=meta,
                settings=settings,
                recommended_action="degraded_reject_and_restart",
            )
            self.assertTrue(res["cleaned"])
            self.assertEqual(res["reason"], "degraded_rejected_auto_reclaim")
            self.assertFalse(wt_dir.exists())

    def test_cloud_prompts_never_leak_degradation_and_restart_spec_varies_cleanly(self) -> None:
        forbidden = ("降智", "top_p", "止损", "DEGRADED_REVIEW", "隔离禁合入", "打回重开", "秒级重开", "降档")
        steer_txt = relay_engine.build_degraded_steer_instruction(
            min_top_p=0.98,
            assistant_turns=22,
            pause_min_turns=22,
            pause_max_turns=30,
            task_id="t-clean-1",
            objective="修复缓存失效问题",
            test_hint="pytest 定向用例",
        )
        turn2_txt = relay_engine.build_degraded_turn2_pause_prompt(
            min_top_p=0.98,
            assistant_turns=24,
            pause_max_turns=30,
            files_changed=["src/cache.py"],
            tests_summary="pytest passed",
            objective="修复缓存失效问题",
            test_hint="pytest 定向用例",
            task_id="t-clean-1",
        )
        for text in (steer_txt, turn2_txt):
            for kw in forbidden:
                self.assertNotIn(kw, text)
            self.assertNotIn("0.98", text)

        # Internal title with degradation tag must be sanitized out of developer_instructions
        ctx = relay_engine.extract_task_prompt_context(
            task_id="t-clean-2",
            workdir=Path("."),
            spec_text="重构调度器并在 src/scheduler.py 中补齐重试与单测",
            title="降智秒级重开第 1/8 次：orig-1",
        )
        dev_inst = relay_engine.build_relay_developer_instructions(
            telemetry.normalize_settings(None)["thresholds"],
            task_context=ctx,
        )
        for kw in forbidden:
            self.assertNotIn(kw, ctx["objective"])
            self.assertNotIn(kw, dev_inst)

        # Restart spec must preserve full original spec, vary phrasing across rounds, and leak zero forbidden terms
        orig = "实现完整的用户权限模块（src/auth.py、tests/test_auth.py），确保整体框架一致且全部单测与构建通过。"
        seen_specs = set()
        for rnd in range(1, 5):
            rephrased = relay_engine.build_degraded_restart_spec(
                orig,
                retry_round=rnd,
                task_context=ctx,
                task_id=f"t-r{rnd}",
            )
            self.assertIn(orig, rephrased)
            self.assertNotEqual(rephrased, orig)
            for kw in forbidden:
                self.assertNotIn(kw, rephrased)
            seen_specs.add(rephrased)
        self.assertGreaterEqual(len(seen_specs), 3)


if __name__ == "__main__":
    unittest.main()
