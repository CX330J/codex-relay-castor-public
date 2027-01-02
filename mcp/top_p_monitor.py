"""Passive zero-overhead Top-P (0.98 vs 1.0) & reasoning-depth degradation monitor.

Implements the passive side-channel architecture:
- Lightweight local transparent proxy (`127.0.0.1:<ephemeral_port>`) injected per-process via
  `-c model_providers.<active>.base_url=...` (zero modification to host ~/.codex/config.toml).
- Supports BOTH HTTP/HTTPS SSE streaming (`read1(4096)` zero-buffer forwarding + 64KB side-channel
  capture with gzip/deflate decompression) AND WebSocket (`Upgrade: websocket` transparent duplex
  tunnel with RFC 6455 server text-frame sniffing).
- Strips `/__relay_tid/<task_id>` routing prefix before forwarding upstream so upstream receives
  byte-for-byte identical paths/headers/bodies while concurrent tasks map 100% accurately.
- Strict redaction: never logs Authorization, API keys, cookies, or prompt bodies.
- Maintains session/task-level minimum `top_p` watermark, JSONL telemetry (`top_p_telemetry.jsonl`),
  and atomic `degraded_tids.txt` watchlist.
"""

from __future__ import annotations

import datetime
import http.client
import json
import os
import re
import select
import socket
import ssl
import struct
import sys
import threading
import time
import zlib
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from castor_platform import file_lock, replace_file
from telemetry import atomic_output, state_transaction

MAX_SESSION_WATERMARKS = 4096
MAX_DEGRADED_KEYS = 2048
MAX_TOP_P_TELEMETRY_BYTES = 20 * 1024 * 1024  # Auto-rotate top_p_telemetry.jsonl at 20 MB (keep .1 backup)

SIDE_BUFFER_LIMIT = 65536
REQ_SCAN_EDGE_BYTES = 8192
MAX_WS_FRAME_SNIFF_BYTES = 131072

RE_PROMPT_CACHE_KEY = re.compile(r'"prompt_cache_key"\s*:\s*"([^"]{4,120})"')
RE_REQ_MODEL = re.compile(r'"model"\s*:\s*"([^"]{1,80})"')
RE_REQ_EFFORT = re.compile(r'"effort"\s*:\s*"([^"]{1,20})"')
RE_FALLBACK_TOP_P = re.compile(r'"top_p"\s*:\s*([0-9]+(?:\.[0-9]+)?)')
RE_FALLBACK_SAFETY_BUF = re.compile(r'"safety_buffering"\s*:\s*(true|false)', re.I)
RE_FALLBACK_RESP_ID = re.compile(r'"id"\s*:\s*"(resp_[^"]{4,120})"')

SAFE_REQ_HEADERS = (
    "x-client-request-id",
    "session_id",
    "x-session-id",
    "conversation_id",
    "x-conversation-id",
    "originator",
)
SAFE_RESP_HEADER_KEYWORDS = (
    "codex",
    "safety",
    "buffer",
    "model",
    "top",
    "tier",
    "openai",
    "ratelimit",
    "request-id",
    "gateway",
    "via",
    "handoff",
)
FORBIDDEN_HEADER_KEYWORDS = ("authorization", "api-key", "apikey", "cookie", "token", "secret")


def _local_ts() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def is_valid_top_p(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        v = float(value)
        if 0.0 <= v <= 1.0:
            return round(v, 6)
    return None


def extract_request_metadata(headers: Dict[str, str], body_bytes: bytes) -> Dict[str, Any]:
    """Extract strictly redacted session correlation keys from headers and first/last 8KB of body."""
    meta: Dict[str, Any] = {}
    lower_headers = {str(k).lower(): str(v).strip() for k, v in (headers or {}).items()}
    for key in SAFE_REQ_HEADERS:
        val = lower_headers.get(key)
        if val:
            meta[key] = val[:160]

    if body_bytes:
        if len(body_bytes) <= REQ_SCAN_EDGE_BYTES * 2:
            snippet = body_bytes.decode("utf-8", errors="ignore")
        else:
            snippet = (
                body_bytes[:REQ_SCAN_EDGE_BYTES].decode("utf-8", errors="ignore")
                + "\n"
                + body_bytes[-REQ_SCAN_EDGE_BYTES:].decode("utf-8", errors="ignore")
            )
        m_cache = RE_PROMPT_CACHE_KEY.search(snippet)
        if m_cache:
            meta["prompt_cache_key"] = m_cache.group(1)
        m_model = RE_REQ_MODEL.search(snippet)
        if m_model:
            meta["req_model"] = m_model.group(1)
        m_effort = RE_REQ_EFFORT.search(snippet)
        if m_effort:
            meta["req_effort"] = m_effort.group(1)
    return meta


def _learned_compaction_path(state_root: Path) -> Path:
    return state_root / "learned_compaction_providers.json"


def load_learned_compaction_providers(state_root: Path) -> Dict[str, Dict[str, Any]]:
    """Read locally auto-learned per-provider compaction capability cache (read-only, fast)."""
    path = _learned_compaction_path(state_root)
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        if isinstance(raw, dict):
            return {str(k).lower(): dict(v) for k, v in raw.items() if isinstance(k, str) and isinstance(v, dict)}
    except (OSError, ValueError):
        pass
    return {}


def record_learned_compaction_provider(
    state_root: Path,
    provider: str,
    *,
    supports_compaction: bool,
    status_code: int,
) -> None:
    """Persist auto-learned compaction capability for an upstream provider strictly locally.

    Never modifies ~/.codex/config.toml or explicit provider_compaction_profiles in settings.
    """
    prov = (provider or "").strip().lower()
    if not prov or prov in ("group", "auto"):
        return
    path = _learned_compaction_path(state_root)
    try:
        state_root.mkdir(parents=True, exist_ok=True)
        with state_transaction(state_root):
            data = load_learned_compaction_providers(state_root)
            prev = data.get(prov) if isinstance(data.get(prov), dict) else {}
            # Once a provider returns 400/404/405/501 on /responses/compact, keep it marked unsupported
            # unless explicitly re-verified with 200; any new failure immediately marks unsupported.
            data[prov] = {
                "supports_compaction": bool(supports_compaction),
                "last_status": int(status_code),
                "learned_from": f"compact_http_{int(status_code)}",
                "learned_at": _local_ts(),
                "observations": int(prev.get("observations") or 0) + 1,
            }
            with atomic_output(path) as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
    except OSError:
        pass


def extract_observed_provider(
    resp_headers: Optional[Dict[str, str]],
    extracted: Optional[Dict[str, Any]] = None,
    req_meta: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """Passively identify the actual upstream provider strictly from local response headers or explicit model prefix.

    Never sends probes or adds headers to upstream requests.
    Routing-group prefixes (`group/`, `auto/`) are intentionally ignored so mixed pools wait for
    actual local `X-Gateway-Via*` headers or `/responses/compact` status observation.
    """
    headers = resp_headers or {}
    for hk in ("x-gateway-via", "x-gateway-via-id", "x-gateway-via-chain", "x-relay-via"):
        val = headers.get(hk)
        if isinstance(val, str) and val.strip():
            # e.g. "relay_compat-2/gpt-6.3-astra" or "relay_strict/gpt-6.3-astra"
            segment = val.strip().split("->")[-1].split(",")[-1].strip()
            provider = segment.split("/", 1)[0].split("#", 1)[0].split("@", 1)[0].strip()
            if provider and provider.lower() not in ("group", "auto"):
                return provider

    for src in (extracted or {}, req_meta or {}):
        for key in ("model", "req_model"):
            mval = src.get(key)
            if isinstance(mval, str) and "/" in mval:
                prefix = mval.split("/", 1)[0].strip()
                if prefix and prefix.lower() not in ("group", "auto"):
                    return prefix
    return None


def filter_safe_response_headers(headers: List[Tuple[str, str]]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for k, v in headers:
        kl = str(k).lower()
        if any(bad in kl for bad in FORBIDDEN_HEADER_KEYWORDS):
            continue
        if any(good in kl for good in SAFE_RESP_HEADER_KEYWORDS):
            out[kl] = str(v)[:200]
    return out


def decode_side_buffer(raw_bytes: bytes, content_encoding: str = "") -> str:
    """Decode potentially truncated 64KB response prefix supporting gzip and deflate."""
    if not raw_bytes:
        return ""
    enc = (content_encoding or "").lower()
    if "gzip" in enc:
        try:
            decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
            return decomp.decompress(raw_bytes).decode("utf-8", errors="ignore")
        except zlib.error:
            pass
    elif "deflate" in enc:
        for wbits in (-zlib.MAX_WBITS, zlib.MAX_WBITS):
            try:
                decomp = zlib.decompressobj(wbits)
                return decomp.decompress(raw_bytes).decode("utf-8", errors="ignore")
            except zlib.error:
                continue
    return raw_bytes.decode("utf-8", errors="ignore")


EFFORT_RANK: Dict[str, int] = {
    "none": 0,
    "minimal": 1,
    "low": 2,
    "medium": 3,
    "high": 4,
    "xhigh": 5,
    "max": 6,
    "ultra": 7,
    "persistent": 8,
}


def is_effort_downgraded(requested: Optional[str], echoed: Optional[str]) -> bool:
    if not isinstance(requested, str) or not isinstance(echoed, str):
        return False
    r_rank = EFFORT_RANK.get(requested.strip().lower())
    e_rank = EFFORT_RANK.get(echoed.strip().lower())
    if r_rank is None or e_rank is None:
        return False
    return e_rank < r_rank


def extract_top_p_from_event_obj(obj: Dict[str, Any]) -> Dict[str, Any]:
    """Extract top_p & response metadata checking both nested `response` dict and top-level event."""
    out: Dict[str, Any] = {}
    if not isinstance(obj, dict):
        return out

    sources: List[Dict[str, Any]] = []
    resp_obj = obj.get("response")
    if isinstance(resp_obj, dict):
        sources.append(resp_obj)
    sources.append(obj)

    for src in sources:
        if "top_p" not in out:
            tp = is_valid_top_p(src.get("top_p"))
            if tp is not None:
                out["top_p"] = tp
        if "temperature" not in out:
            temp = src.get("temperature")
            if isinstance(temp, (int, float)) and not isinstance(temp, bool):
                out["temperature"] = round(float(temp), 6)
        if "id" not in out and isinstance(src.get("id"), str) and src["id"].strip():
            out["id"] = src["id"].strip()[:120]
        if "model" not in out and isinstance(src.get("model"), str) and src["model"].strip():
            out["model"] = src["model"].strip()[:120]
        if "service_tier" not in out and isinstance(src.get("service_tier"), str) and src["service_tier"].strip():
            out["service_tier"] = src["service_tier"].strip()[:60]
        if "prompt_cache_key" not in out and isinstance(src.get("prompt_cache_key"), str) and src["prompt_cache_key"].strip():
            out["prompt_cache_key"] = src["prompt_cache_key"].strip()[:120]
        if "safety_buffering" not in out and isinstance(src.get("safety_buffering"), bool):
            out["safety_buffering"] = src["safety_buffering"]
        if "resp_reasoning_effort" not in out:
            r_obj = src.get("reasoning")
            if isinstance(r_obj, dict) and isinstance(r_obj.get("effort"), str) and r_obj["effort"].strip():
                out["resp_reasoning_effort"] = r_obj["effort"].strip().lower()[:30]
        if "max_output_tokens" not in out and isinstance(src.get("max_output_tokens"), int):
            out["max_output_tokens"] = src["max_output_tokens"]
        if "truncation" not in out and isinstance(src.get("truncation"), str) and src["truncation"].strip():
            out["truncation"] = src["truncation"].strip()[:40]
        for k, v in src.items():
            if isinstance(k, str) and k.lower().startswith("x-codex-safety-buffering"):
                out[k.lower()] = v
    return out


def parse_sse_top_p(raw_bytes: bytes, content_encoding: str = "") -> Dict[str, Any]:
    """Parse SSE/JSON response prefix (<=64KB) for `top_p`, `id`, `model`, `safety_buffering`."""
    text = decode_side_buffer(raw_bytes, content_encoding)
    if not text:
        return {}

    found: Dict[str, Any] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("data:"):
            payload = line[5:].strip()
            if not payload or payload == "[DONE]":
                continue
        elif line.startswith("{"):
            payload = line
        else:
            continue

        try:
            obj = json.loads(payload)
        except ValueError:
            # Truncated JSON fallback regex
            if "top_p" not in found:
                m_tp = RE_FALLBACK_TOP_P.search(payload)
                if m_tp:
                    tp = is_valid_top_p(float(m_tp.group(1)))
                    if tp is not None:
                        found["top_p"] = tp
            if "safety_buffering" not in found:
                m_sb = RE_FALLBACK_SAFETY_BUF.search(payload)
                if m_sb:
                    found["safety_buffering"] = m_sb.group(1).lower() == "true"
            if "id" not in found:
                m_id = RE_FALLBACK_RESP_ID.search(payload)
                if m_id:
                    found["id"] = m_id.group(1)
            continue

        if isinstance(obj, dict):
            ev_type = str(obj.get("type") or "")
            if ev_type and ev_type not in ("response.created", "response.in_progress", "response.completed"):
                # Still inspect if top_p directly appears on non-standard event
                if "top_p" not in obj and not isinstance(obj.get("response"), dict):
                    continue
            extracted = extract_top_p_from_event_obj(obj)
            if "top_p" in extracted:
                prev_tp = found.get("top_p")
                found["top_p"] = extracted["top_p"] if prev_tp is None else min(prev_tp, extracted["top_p"])
            for k, v in extracted.items():
                if k == "top_p":
                    continue
                if k == "safety_buffering" and v is True:
                    found[k] = True
                else:
                    found.setdefault(k, v)

    if "top_p" not in found:
        m_tp = RE_FALLBACK_TOP_P.search(text)
        if m_tp:
            try:
                tp = is_valid_top_p(float(m_tp.group(1)))
                if tp is not None:
                    found["top_p"] = tp
            except ValueError:
                pass
    if "safety_buffering" not in found:
        m_sb = RE_FALLBACK_SAFETY_BUF.search(text)
        if m_sb:
            found["safety_buffering"] = m_sb.group(1).lower() == "true"
    return found


class WebSocketFrameSniffer:
    """Incremental RFC 6455 server->client frame sniffer for `response.created` top_p extraction.

    Supports both uncompressed frames and RFC 7692 `permessage-deflate` (RSV1=0x40) compressed frames
    so passive sniffing remains 100% transparent without stripping client/server extensions.
    """

    def __init__(self, on_observation: Callable[[Dict[str, Any]], None]) -> None:
        self._buf = bytearray()
        self._frag_buf = bytearray()
        self._frag_compressed = False
        self._deflate_ctx = zlib.decompressobj(-zlib.MAX_WBITS)
        self._on_observation = on_observation

    def _decompress_pmce(self, payload: bytes) -> bytes:
        if not payload:
            return b""
        tail = b"\x00\x00\xff\xff"
        try:
            out = self._deflate_ctx.decompress(payload + tail, MAX_WS_FRAME_SNIFF_BYTES)
            if out:
                return out
        except zlib.error:
            self._deflate_ctx = zlib.decompressobj(-zlib.MAX_WBITS)
        try:
            fresh = zlib.decompressobj(-zlib.MAX_WBITS)
            return fresh.decompress(payload + tail, MAX_WS_FRAME_SNIFF_BYTES)
        except zlib.error:
            return b""

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        self._buf.extend(chunk)
        # Prevent unbounded memory if binary or non-WS noise appears
        if len(self._buf) > MAX_WS_FRAME_SNIFF_BYTES * 4:
            self._buf.clear()
            self._frag_buf.clear()
            self._frag_compressed = False
            return

        while len(self._buf) >= 2:
            b0 = self._buf[0]
            b1 = self._buf[1]
            fin = bool(b0 & 0x80)
            rsv1 = bool(b0 & 0x40)
            opcode = b0 & 0x0F
            masked = bool(b1 & 0x80)
            length = b1 & 0x7F
            idx = 2
            if length == 126:
                if len(self._buf) < 4:
                    return
                length = struct.unpack("!H", self._buf[2:4])[0]
                idx = 4
            elif length == 127:
                if len(self._buf) < 10:
                    return
                length = struct.unpack("!Q", self._buf[2:10])[0]
                idx = 10
            mask_len = 4 if masked else 0
            total_needed = idx + mask_len + length
            if length > MAX_WS_FRAME_SNIFF_BYTES * 8:
                # Too large to buffer in sniffer; reset safely without affecting tunnel forwarding
                self._buf.clear()
                self._frag_buf.clear()
                self._frag_compressed = False
                return
            if len(self._buf) < total_needed:
                return

            mask_key = bytes(self._buf[idx : idx + 4]) if masked else b""
            payload_start = idx + mask_len
            payload = bytearray(self._buf[payload_start:total_needed])
            del self._buf[:total_needed]

            if masked and mask_key:
                for i in range(len(payload)):
                    payload[i] ^= mask_key[i & 3]

            if opcode == 0x1:  # text frame
                if fin:
                    raw_msg = self._decompress_pmce(bytes(payload)) if rsv1 else bytes(payload)
                    self._inspect_text(raw_msg)
                else:
                    self._frag_buf = bytearray(payload[:MAX_WS_FRAME_SNIFF_BYTES])
                    self._frag_compressed = rsv1
            elif opcode == 0x0:  # continuation
                if len(self._frag_buf) < MAX_WS_FRAME_SNIFF_BYTES:
                    self._frag_buf.extend(payload[: MAX_WS_FRAME_SNIFF_BYTES - len(self._frag_buf)])
                if fin and self._frag_buf:
                    raw_msg = self._decompress_pmce(bytes(self._frag_buf)) if self._frag_compressed else bytes(self._frag_buf)
                    self._inspect_text(raw_msg)
                    self._frag_buf.clear()
                    self._frag_compressed = False

    def _inspect_text(self, payload: bytes) -> None:
        if b"top_p" not in payload and b"response.created" not in payload and b"response.in_progress" not in payload:
            return
        text = payload[:MAX_WS_FRAME_SNIFF_BYTES].decode("utf-8", errors="ignore").strip()
        if not text:
            return
        extracted: Dict[str, Any] = {}
        ev_type = ""
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                ev_type = str(obj.get("type") or "")
                if not ev_type or ev_type in ("response.created", "response.in_progress", "response.completed") or "top_p" in obj:
                    extracted = extract_top_p_from_event_obj(obj)
                    if ev_type and extracted:
                        extracted["event_type"] = ev_type
        except ValueError:
            extracted = parse_sse_top_p(payload[:SIDE_BUFFER_LIMIT])
        # Emit whenever top_p is present OR on response.created with any non-sensitive metadata
        # (allows purely local passive capture for providers that omit top_p).
        if "top_p" in extracted or (ev_type == "response.created" and extracted):
            self._on_observation(extracted)


class ReasoningDepthTracker:
    """Cross-check reasoning_output_tokens distribution alongside top_p signal."""

    def __init__(self) -> None:
        self.samples: List[int] = []

    def add_usage(self, last_usage: Dict[str, int]) -> None:
        val = int(last_usage.get("reasoning_output_tokens") or 0)
        self.samples.append(max(0, val))

    def summary(self, *, avg_threshold: int = 80, zero_ratio_threshold: float = 0.5) -> Dict[str, Any]:
        count = len(self.samples)
        if count == 0:
            return {
                "samples": 0,
                "avg_reasoning_tokens": None,
                "median_reasoning_tokens": None,
                "zero_reasoning_count": 0,
                "zero_reasoning_ratio": None,
                "shallow_thinking_warning": False,
            }
        ordered = sorted(self.samples)
        avg = round(sum(ordered) / count, 1)
        mid = count // 2
        median = ordered[mid] if count % 2 == 1 else round((ordered[mid - 1] + ordered[mid]) / 2.0, 1)
        zeros = sum(1 for x in ordered if x == 0)
        zratio = round(zeros / count, 3)
        shallow = count >= 4 and (avg < avg_threshold or zratio > zero_ratio_threshold)
        return {
            "samples": count,
            "avg_reasoning_tokens": avg,
            "median_reasoning_tokens": median,
            "zero_reasoning_count": zeros,
            "zero_reasoning_ratio": zratio,
            "shallow_thinking_warning": shallow,
        }


class PassiveTopPProxy:
    """Local transparent HTTP/HTTPS + WebSocket passive sniffer proxy for `top_p` monitoring."""

    def __init__(self, upstream_base_url: str, state_root: Path) -> None:
        parsed = urlsplit(upstream_base_url.strip())
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError(f"不支持的上游地址：{upstream_base_url}")
        self.upstream_base_url = upstream_base_url.strip().rstrip("/")
        self.scheme = parsed.scheme
        self.upstream_host = parsed.hostname
        self.upstream_port = parsed.port or (443 if self.scheme == "https" else 80)
        self.upstream_path_prefix = parsed.path.rstrip("/")
        self.state_root = state_root
        self.top_p_threshold: float = 0.999
        self.block_auxiliary_models: bool = True
        self.blocked_auxiliary_models: List[str] = ["gpt-5.6-luna"]

        self._lock = threading.Lock()
        self._task_watermarks: Dict[str, Dict[str, Any]] = {}
        self._task_compaction: Dict[str, Dict[str, Any]] = {}
        self._task_metadata: Dict[str, Dict[str, Any]] = {}
        self._task_primary_models: Dict[str, str] = {}
        self._session_watermarks: Dict[str, float] = {}
        self._degraded_keys: set[str] = set()
        self._stop_event = threading.Event()
        self._server_sock: Optional[socket.socket] = None
        self._accept_thread: Optional[threading.Thread] = None
        self.listen_port: int = 0

    def start(self) -> int:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(64)
        srv.settimeout(0.5)
        self._server_sock = srv
        self.listen_port = int(srv.getsockname()[1])
        self._accept_thread = threading.Thread(target=self._accept_loop, name=f"top-p-proxy-{self.listen_port}", daemon=True)
        self._accept_thread.start()
        return self.listen_port

    def stop(self) -> None:
        self._stop_event.set()
        srv = self._server_sock
        self._server_sock = None
        if srv is not None:
            try:
                srv.close()
            except OSError:
                pass

    def build_task_base_url(self, task_id: str) -> str:
        safe_tid = re.sub(r"[^a-zA-Z0-9._-]+", "-", task_id or "default")
        prefix = self.upstream_path_prefix
        return f"http://127.0.0.1:{self.listen_port}/__relay_tid/{safe_tid}{prefix}"

    def record_observation(
        self,
        *,
        task_id: Optional[str],
        path: str,
        status: int,
        dur_s: float,
        transport: str,
        req_meta: Dict[str, Any],
        resp_headers: Dict[str, str],
        extracted: Dict[str, Any],
        top_p_threshold: float = 0.999,
    ) -> None:
        tp = is_valid_top_p(extracted.get("top_p"))
        safe_path = str(path or "/").split("?", 1)[0]
        record: Dict[str, Any] = {
            "ts": _local_ts(),
            "task_id": task_id,
            "path": safe_path,
            "status": status,
            "dur_s": round(dur_s, 2),
            "transport": transport,
            **req_meta,
            **extracted,
        }
        if resp_headers:
            record["resp_headers"] = resp_headers

        # Write redacted JSONL telemetry under a dedicated lock (decoupled from .telemetry.lock)
        # with automatic 20 MB size-capped rotation so disk usage never grows unbounded.
        try:
            self.state_root.mkdir(parents=True, exist_ok=True)
            tel_path = self.state_root / "top_p_telemetry.jsonl"
            with file_lock(self.state_root / ".top_p_telemetry.lock"):
                try:
                    if tel_path.is_file() and tel_path.stat().st_size >= MAX_TOP_P_TELEMETRY_BYTES:
                        replace_file(tel_path, self.state_root / "top_p_telemetry.jsonl.1")
                except OSError:
                    pass
                with tel_path.open("a", encoding="utf-8", newline="\n") as fh:
                    fh.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
        except OSError:
            pass

        # Passively track actual upstream route (from local gateway response headers),
        # real upstream API call count (HTTP /responses + WS response.created), and
        # native `/responses/compact` outcomes strictly in local memory (+ local auto-learn cache).
        observed_provider = extract_observed_provider(resp_headers, extracted, req_meta)
        lower_resp_headers = {str(k).strip().lower(): v for k, v in (resp_headers or {}).items()}
        gw_handoff_raw = str(lower_resp_headers.get("x-pirten-handoff-status") or "").strip().lower()
        gw_handoff_status = gw_handoff_raw if gw_handoff_raw in ("warn", "rotate_required") else None
        clean_p = safe_path.rstrip("/").lower()
        is_compact_path = clean_p.endswith("/responses/compact")
        ev_type_obs = str(extracted.get("event_type") or "")
        transport_low = str(transport or "").strip().lower()
        is_ws_transport = transport_low in ("ws", "responses_websocket")
        is_non_call_transport = transport_low in ("responses_websocket_handshake", "local_aux_blocked")
        is_counted_api_call = (
            (not is_compact_path)
            and (not is_non_call_transport)
            and (
                (is_ws_transport and ev_type_obs == "response.created")
                or (
                    (not is_ws_transport)
                    and (clean_p.endswith("/responses") or clean_p.endswith("/chat/completions"))
                )
            )
        )
        learned_to_persist: Optional[Tuple[str, bool, int]] = None
        if task_id and (observed_provider or is_compact_path or gw_handoff_status or is_counted_api_call):
            with self._lock:
                cinfo = self._task_compaction.setdefault(
                    task_id,
                    {
                        "provider": None,
                        "capability": "unknown",  # unknown | supported | unsupported
                        "compaction_count": 0,
                        "last_compact_status": None,
                        "handoff_status": None,
                        "api_calls": 0,
                        "last_updated_at": None,
                    },
                )
                if is_counted_api_call:
                    cinfo["api_calls"] = int(cinfo.get("api_calls") or 0) + 1
                if observed_provider:
                    cinfo["provider"] = observed_provider
                if gw_handoff_status:
                    # Never downgrade rotate_required back to warn within the same task
                    if gw_handoff_status == "rotate_required" or cinfo.get("handoff_status") != "rotate_required":
                        cinfo["handoff_status"] = gw_handoff_status
                if is_compact_path:
                    cinfo["last_compact_status"] = int(status)
                    effective_prov = cinfo.get("provider") or observed_provider
                    if 200 <= int(status) < 300:
                        cinfo["capability"] = "supported"
                        cinfo["compaction_count"] = int(cinfo.get("compaction_count") or 0) + 1
                        if effective_prov:
                            learned_to_persist = (str(effective_prov), True, int(status))
                    elif int(status) in (400, 404, 405, 501):
                        cinfo["capability"] = "unsupported"
                        if effective_prov:
                            learned_to_persist = (str(effective_prov), False, int(status))
                cinfo["last_updated_at"] = _local_ts()
        if learned_to_persist is not None:
            record_learned_compaction_provider(
                self.state_root,
                learned_to_persist[0],
                supports_compaction=learned_to_persist[1],
                status_code=learned_to_persist[2],
            )

        # Passively record non-sensitive response metadata signals per task (responseId format,
        # echoed reasoning.effort vs requested effort, safety_buffering) for provider-bound detectors.
        if task_id and extracted:
            resp_id = extracted.get("id")
            echoed_eff = extracted.get("resp_reasoning_effort")
            req_eff = req_meta.get("req_effort")
            sb_seen = extracted.get("safety_buffering") is True
            ev_type = str(extracted.get("event_type") or "")
            with self._lock:
                minfo = self._task_metadata.setdefault(
                    task_id,
                    {
                        "response_created_count": 0,
                        "response_ids_seen": [],
                        "last_response_id": None,
                        "requested_effort": None,
                        "echoed_efforts": [],
                        "last_echoed_effort": None,
                        "effort_downgrade_hits": [],
                        "safety_buffering_seen": False,
                        "last_observed_at": None,
                    },
                )
                if ev_type == "response.created" or resp_id:
                    if ev_type == "response.created":
                        minfo["response_created_count"] = int(minfo.get("response_created_count") or 0) + 1
                if isinstance(resp_id, str) and resp_id:
                    minfo["last_response_id"] = resp_id
                    if resp_id not in minfo["response_ids_seen"] and len(minfo["response_ids_seen"]) < 64:
                        minfo["response_ids_seen"].append(resp_id)
                if isinstance(req_eff, str) and req_eff.strip():
                    minfo["requested_effort"] = req_eff.strip().lower()
                if isinstance(echoed_eff, str) and echoed_eff.strip():
                    eff_low = echoed_eff.strip().lower()
                    minfo["last_echoed_effort"] = eff_low
                    if eff_low not in minfo["echoed_efforts"] and len(minfo["echoed_efforts"]) < 16:
                        minfo["echoed_efforts"].append(eff_low)
                    effective_req = minfo.get("requested_effort")
                    if is_effort_downgraded(effective_req, eff_low) and len(minfo["effort_downgrade_hits"]) < 16:
                        minfo["effort_downgrade_hits"].append(
                            {"requested": effective_req, "echoed": eff_low, "response_id": resp_id}
                        )
                if sb_seen:
                    minfo["safety_buffering_seen"] = True
                minfo["last_observed_at"] = _local_ts()

        if tp is None:
            return

        degraded_changed = False
        corr_keys = [
            k
            for k in (
                req_meta.get("x-client-request-id"),
                req_meta.get("session_id"),
                req_meta.get("x-session-id"),
                req_meta.get("prompt_cache_key"),
                extracted.get("prompt_cache_key"),
                task_id,
            )
            if isinstance(k, str) and k.strip()
        ]
        with self._lock:
            if task_id:
                info = self._task_watermarks.setdefault(
                    task_id,
                    {
                        "min_top_p": tp,
                        "last_top_p": tp,
                        "observations": 0,
                        "degraded_observations": 0,
                        "safety_buffering_seen": False,
                        "transport": transport,
                        "last_response_id": None,
                        "last_model": None,
                        "last_observed_at": None,
                    },
                )
                info["min_top_p"] = min(info["min_top_p"], tp)
                info["last_top_p"] = tp
                info["observations"] += 1
                if tp < top_p_threshold:
                    info["degraded_observations"] += 1
                if extracted.get("safety_buffering") is True:
                    info["safety_buffering_seen"] = True
                info["transport"] = transport
                if extracted.get("id"):
                    info["last_response_id"] = extracted["id"]
                if extracted.get("model"):
                    info["last_model"] = extracted["model"]
                info["last_observed_at"] = _local_ts()

            for ck in corr_keys:
                prev = self._session_watermarks.get(ck)
                self._session_watermarks[ck] = tp if prev is None else min(prev, tp)
                if self._session_watermarks[ck] < top_p_threshold and ck not in self._degraded_keys:
                    self._degraded_keys.add(ck)
                    degraded_changed = True

            # Evict oldest entries so long-running MCP server memory stays strictly bounded
            while len(self._session_watermarks) > MAX_SESSION_WATERMARKS:
                oldest_key = next(iter(self._session_watermarks))
                self._session_watermarks.pop(oldest_key, None)
            if len(self._degraded_keys) > MAX_DEGRADED_KEYS:
                excess = len(self._degraded_keys) - MAX_DEGRADED_KEYS
                for k in sorted(self._degraded_keys)[:excess]:
                    self._degraded_keys.discard(k)

            degraded_snapshot = sorted(self._degraded_keys) if degraded_changed else None

        if degraded_snapshot is not None:
            try:
                with atomic_output(self.state_root / "degraded_tids.txt") as fh:
                    fh.write("\n".join(degraded_snapshot) + "\n")
            except OSError:
                pass

    def get_task_signal(self, task_id: str, top_p_threshold: float = 0.999) -> Dict[str, Any]:
        with self._lock:
            info = dict(self._task_watermarks.get(task_id) or {})
        min_tp = info.get("min_top_p")
        degraded = bool(isinstance(min_tp, (int, float)) and min_tp < top_p_threshold)
        return {
            "observed": bool(info),
            "min_top_p": min_tp,
            "last_top_p": info.get("last_top_p"),
            "observations": int(info.get("observations") or 0),
            "degraded_observations": int(info.get("degraded_observations") or 0),
            "safety_buffering_seen": bool(info.get("safety_buffering_seen")),
            "transport": info.get("transport"),
            "last_response_id": info.get("last_response_id"),
            "last_model": info.get("last_model"),
            "last_observed_at": info.get("last_observed_at"),
            "degraded": degraded,
            "threshold": top_p_threshold,
        }

    def get_task_metadata_signals(self, task_id: str) -> Dict[str, Any]:
        with self._lock:
            info = dict(self._task_metadata.get(task_id) or {})
        return {
            "observed": bool(info),
            "response_created_count": int(info.get("response_created_count") or 0),
            "response_ids_seen": list(info.get("response_ids_seen") or []),
            "last_response_id": info.get("last_response_id"),
            "requested_effort": info.get("requested_effort"),
            "echoed_efforts": list(info.get("echoed_efforts") or []),
            "last_echoed_effort": info.get("last_echoed_effort"),
            "effort_downgrade_hits": list(info.get("effort_downgrade_hits") or []),
            "safety_buffering_seen": bool(info.get("safety_buffering_seen")),
            "last_observed_at": info.get("last_observed_at"),
        }

    def get_task_compaction_state(self, task_id: str) -> Dict[str, Any]:
        with self._lock:
            info = dict(self._task_compaction.get(task_id) or {})
        return {
            "provider": info.get("provider"),
            "capability": str(info.get("capability") or "unknown"),
            "compaction_count": int(info.get("compaction_count") or 0),
            "last_compact_status": info.get("last_compact_status"),
            "handoff_status": info.get("handoff_status"),
            "api_calls": int(info.get("api_calls") or 0),
            "last_updated_at": info.get("last_updated_at"),
        }

    def reset_task_segment_counters(self, task_id: Optional[str]) -> None:
        """Reset per-segment upstream call count & gateway handoff header when rolling over to Segment 2+."""
        if not task_id:
            return
        with self._lock:
            info = self._task_compaction.get(str(task_id))
            if isinstance(info, dict):
                info["api_calls"] = 0
                info["handoff_status"] = None
                info["last_updated_at"] = _local_ts()

    def register_task_model(self, task_id: Optional[str], primary_model: Optional[str]) -> None:
        if not task_id or not primary_model:
            return
        with self._lock:
            self._task_primary_models[str(task_id)] = str(primary_model).strip()

    def _should_block_auxiliary_model(self, task_id: Optional[str], req_model: Optional[str]) -> bool:
        if not self.block_auxiliary_models or not req_model:
            return False
        rm = str(req_model).strip().lower()
        if not rm:
            return False
        with self._lock:
            blocked = {str(m).strip().lower() for m in (self.blocked_auxiliary_models or []) if str(m).strip()}
            primary = (self._task_primary_models.get(str(task_id)) or "").strip().lower() if task_id else ""
        if rm not in blocked:
            return False
        # Never block if the user explicitly chose this model as the task's primary model
        if primary and (primary == rm or primary.endswith("/" + rm)):
            return False
        return True

    def clear_task(self, task_id: str) -> None:
        with self._lock:
            self._task_watermarks.pop(task_id, None)
            self._task_compaction.pop(task_id, None)
            self._task_metadata.pop(task_id, None)
            self._task_primary_models.pop(task_id, None)
            self._session_watermarks.pop(task_id, None)

    def _accept_loop(self) -> None:
        while not self._stop_event.is_set():
            srv = self._server_sock
            if srv is None:
                break
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_client, args=(conn,), daemon=True).start()

    @staticmethod
    def _recv_until_headers(conn: socket.socket) -> Tuple[bytes, bytes]:
        buf = bytearray()
        conn.settimeout(30.0)
        while b"\r\n\r\n" not in buf:
            chunk = conn.recv(4096)
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > 131072:
                break
        sep = buf.find(b"\r\n\r\n")
        if sep == -1:
            return bytes(buf), b""
        return bytes(buf[:sep]), bytes(buf[sep + 4 :])

    @staticmethod
    def _read_exact_body(conn: socket.socket, initial: bytes, content_length: int) -> bytes:
        buf = bytearray(initial)
        while len(buf) < content_length:
            chunk = conn.recv(min(65536, content_length - len(buf)))
            if not chunk:
                break
            buf.extend(chunk)
        return bytes(buf[:content_length])

    @staticmethod
    def _read_chunked_body(conn: socket.socket, initial: bytes) -> bytes:
        buf = bytearray(initial)
        out = bytearray()
        while True:
            while b"\r\n" not in buf:
                chunk = conn.recv(8192)
                if not chunk:
                    return bytes(out)
                buf.extend(chunk)
            line_end = buf.find(b"\r\n")
            size_line = bytes(buf[:line_end]).split(b";", 1)[0].strip()
            del buf[: line_end + 2]
            try:
                chunk_size = int(size_line, 16)
            except ValueError:
                return bytes(out)
            if chunk_size == 0:
                return bytes(out)
            while len(buf) < chunk_size + 2:
                more = conn.recv(min(65536, chunk_size + 2 - len(buf)))
                if not more:
                    break
                buf.extend(more)
            out.extend(buf[:chunk_size])
            del buf[: chunk_size + 2]

    @staticmethod
    def _strip_task_prefix(raw_path: str) -> Tuple[Optional[str], str]:
        if raw_path.startswith("/__relay_tid/"):
            rest = raw_path[len("/__relay_tid/") :]
            slash = rest.find("/")
            if slash == -1:
                return rest or None, "/"
            tid = rest[:slash] or None
            clean = rest[slash:] or "/"
            return tid, clean
        return None, raw_path

    def _open_upstream_socket(self) -> socket.socket:
        raw = socket.create_connection((self.upstream_host, self.upstream_port), timeout=30.0)
        if self.scheme == "https":
            ctx = ssl.create_default_context()
            return ctx.wrap_socket(raw, server_hostname=self.upstream_host)
        return raw

    def _handle_client(self, conn: socket.socket) -> None:
        try:
            raw_head, rest = self._recv_until_headers(conn)
            if not raw_head:
                return
            lines = raw_head.decode("latin-1", errors="replace").split("\r\n")
            if not lines:
                return
            req_parts = lines[0].split(" ")
            if len(req_parts) < 3:
                return
            method, raw_path, proto = req_parts[0], req_parts[1], req_parts[2]
            task_id, upstream_path = self._strip_task_prefix(raw_path)

            header_pairs: List[Tuple[str, str]] = []
            headers_dict: Dict[str, str] = {}
            for ln in lines[1:]:
                if ":" not in ln:
                    continue
                k, v = ln.split(":", 1)
                ks, vs = k.strip(), v.strip()
                header_pairs.append((ks, vs))
                headers_dict[ks.lower()] = vs

            upgrade = headers_dict.get("upgrade", "").lower()
            if upgrade == "websocket":
                self._handle_websocket(conn, method, upstream_path, proto, header_pairs, headers_dict, rest, task_id)
            else:
                self._handle_http(conn, method, upstream_path, header_pairs, headers_dict, rest, task_id)
        except Exception:
            try:
                conn.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _handle_websocket(
        self,
        client_sock: socket.socket,
        method: str,
        upstream_path: str,
        proto: str,
        header_pairs: List[Tuple[str, str]],
        headers_dict: Dict[str, str],
        extra_bytes: bytes,
        task_id: Optional[str],
    ) -> None:
        started = time.monotonic()
        req_meta = extract_request_metadata(headers_dict, b"")
        host_header = (
            f"{self.upstream_host}:{self.upstream_port}"
            if (self.scheme == "http" and self.upstream_port != 80) or (self.scheme == "https" and self.upstream_port != 443)
            else self.upstream_host
        )
        rebuilt = [f"{method} {upstream_path} {proto}"]
        for k, v in header_pairs:
            if k.lower() == "host":
                rebuilt.append(f"Host: {host_header}")
            else:
                rebuilt.append(f"{k}: {v}")
        handshake_req = ("\r\n".join(rebuilt) + "\r\n\r\n").encode("latin-1") + extra_bytes

        up_sock = self._open_upstream_socket()
        try:
            up_sock.sendall(handshake_req)
            up_head, up_rest = self._recv_until_headers(up_sock)
            if not up_head:
                return
            client_sock.sendall(up_head + b"\r\n\r\n")

            up_lines = up_head.decode("latin-1", errors="replace").split("\r\n")
            status_code = 101
            if up_lines:
                sp = up_lines[0].split(" ")
                if len(sp) >= 2 and sp[1].isdigit():
                    status_code = int(sp[1])
            up_resp_headers: List[Tuple[str, str]] = []
            for ln in up_lines[1:]:
                if ":" in ln:
                    k, v = ln.split(":", 1)
                    up_resp_headers.append((k.strip(), v.strip()))
            safe_resp_headers = filter_safe_response_headers(up_resp_headers)

            if safe_resp_headers and task_id:
                self.record_observation(
                    task_id=task_id,
                    path=upstream_path,
                    status=status_code,
                    dur_s=time.monotonic() - started,
                    transport="responses_websocket_handshake",
                    req_meta=req_meta,
                    resp_headers=safe_resp_headers,
                    extracted={},
                    top_p_threshold=self.top_p_threshold,
                )

            def _on_ws_obs(extracted: Dict[str, Any]) -> None:
                self.record_observation(
                    task_id=task_id,
                    path=upstream_path,
                    status=status_code,
                    dur_s=time.monotonic() - started,
                    transport="responses_websocket",
                    req_meta=req_meta,
                    resp_headers=safe_resp_headers,
                    extracted=extracted,
                    top_p_threshold=self.top_p_threshold,
                )

            sniffer = WebSocketFrameSniffer(_on_ws_obs)
            if up_rest:
                if status_code == 101:
                    try:
                        sniffer.feed(up_rest)
                    except Exception:
                        pass
                client_sock.sendall(up_rest)

            if status_code != 101:
                return

            client_sock.settimeout(None)
            up_sock.settimeout(None)
            sockets = [client_sock, up_sock]
            while not self._stop_event.is_set():
                readable, _, exceptional = select.select(sockets, [], sockets, 1.0)
                if exceptional:
                    break
                for sock in readable:
                    try:
                        data = sock.recv(16384)
                    except OSError:
                        data = b""
                    if not data:
                        return
                    if sock is client_sock:
                        up_sock.sendall(data)
                    else:
                        try:
                            sniffer.feed(data)
                        except Exception:
                            pass
                        client_sock.sendall(data)
        finally:
            try:
                up_sock.close()
            except OSError:
                pass

    def _handle_http(
        self,
        client_sock: socket.socket,
        method: str,
        upstream_path: str,
        header_pairs: List[Tuple[str, str]],
        headers_dict: Dict[str, str],
        initial_body: bytes,
        task_id: Optional[str],
    ) -> None:
        started = time.monotonic()
        te = headers_dict.get("transfer-encoding", "").lower()
        if "chunked" in te:
            body_bytes = self._read_chunked_body(client_sock, initial_body)
        elif "content-length" in headers_dict:
            try:
                cl = max(0, int(headers_dict["content-length"]))
            except ValueError:
                cl = 0
            body_bytes = self._read_exact_body(client_sock, initial_body, cl)
        else:
            body_bytes = initial_body

        req_meta = extract_request_metadata(headers_dict, body_bytes)

        # Locally block unwanted Codex auxiliary model requests (e.g. bare `gpt-5.6-luna` for
        # Guardian review / thread title / background memory) so they never hit or stall upstream.
        if self._should_block_auxiliary_model(task_id, req_meta.get("req_model")):
            blocked_model = str(req_meta.get("req_model") or "")
            err_body = json.dumps(
                {
                    "error": {
                        "message": f"Auxiliary model '{blocked_model}' is disabled locally by codex-relay-castor.",
                        "type": "invalid_request_error",
                        "code": "auxiliary_model_disabled",
                    }
                },
                ensure_ascii=False,
            ).encode("utf-8")
            resp_head = (
                "HTTP/1.1 400 Bad Request\r\n"
                "Content-Type: application/json\r\n"
                f"Content-Length: {len(err_body)}\r\n"
                "Connection: close\r\n\r\n"
            ).encode("latin-1")
            try:
                client_sock.sendall(resp_head + err_body)
            except OSError:
                pass
            self.record_observation(
                task_id=task_id,
                path=upstream_path,
                status=400,
                dur_s=time.monotonic() - started,
                transport="local_aux_blocked",
                req_meta=req_meta,
                resp_headers={},
                extracted={"blocked_locally": True},
                top_p_threshold=self.top_p_threshold,
            )
            return

        host_header = (
            f"{self.upstream_host}:{self.upstream_port}"
            if (self.scheme == "http" and self.upstream_port != 80) or (self.scheme == "https" and self.upstream_port != 443)
            else self.upstream_host
        )
        fwd_headers: Dict[str, str] = {}
        for k, v in header_pairs:
            kl = k.lower()
            if kl in ("host", "content-length", "transfer-encoding", "connection", "proxy-connection"):
                continue
            fwd_headers[k] = v
        fwd_headers["Host"] = host_header
        if body_bytes or method.upper() in ("POST", "PUT", "PATCH"):
            fwd_headers["Content-Length"] = str(len(body_bytes))

        if self.scheme == "https":
            up_conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                self.upstream_host,
                self.upstream_port,
                timeout=300.0,
                context=ssl.create_default_context(),
            )
        else:
            up_conn = http.client.HTTPConnection(self.upstream_host, self.upstream_port, timeout=300.0)

        try:
            up_conn.request(method, upstream_path, body=body_bytes if body_bytes else None, headers=fwd_headers)
            resp = up_conn.getresponse()
            resp_headers_list = resp.getheaders()
            content_encoding = resp.getheader("Content-Encoding") or ""
            safe_resp_headers = filter_safe_response_headers(resp_headers_list)

            # Build streaming response headers with chunked transfer encoding
            status_line = f"HTTP/1.1 {resp.status} {resp.reason}\r\n"
            out_lines = [status_line]
            for hk, hv in resp_headers_list:
                hkl = hk.lower()
                if hkl in ("transfer-encoding", "content-length", "connection"):
                    continue
                out_lines.append(f"{hk}: {hv}\r\n")
            out_lines.append("Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n")
            client_sock.sendall("".join(out_lines).encode("latin-1"))

            side_buf = bytearray()
            resp_status = resp.status
            recorded = False

            def _flush_sse_observation() -> None:
                nonlocal recorded
                if recorded:
                    return
                recorded = True
                try:
                    extracted = parse_sse_top_p(bytes(side_buf), content_encoding)
                    clean_path = upstream_path.split("?", 1)[0].rstrip("/")
                    if extracted or clean_path.endswith("/responses") or clean_path.endswith("/responses/compact"):
                        self.record_observation(
                            task_id=task_id,
                            path=upstream_path,
                            status=resp_status,
                            dur_s=time.monotonic() - started,
                            transport="http_sse",
                            req_meta=req_meta,
                            resp_headers=safe_resp_headers,
                            extracted=extracted,
                            top_p_threshold=self.top_p_threshold,
                        )
                except Exception:
                    pass

            try:
                while True:
                    chunk = resp.read1(4096) if hasattr(resp, "read1") else resp.read(4096)
                    if not chunk:
                        break
                    if len(side_buf) < SIDE_BUFFER_LIMIT:
                        remain = SIDE_BUFFER_LIMIT - len(side_buf)
                        side_buf.extend(chunk[:remain])
                    frame = f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n"
                    client_sock.sendall(frame)
                _flush_sse_observation()
                client_sock.sendall(b"0\r\n\r\n")
            finally:
                _flush_sse_observation()
        finally:
            try:
                up_conn.close()
            except Exception:
                pass


_SHARED_TOP_P = sys.modules.get("_relay_shared_state")
_PROXY_REGISTRY_LOCK = getattr(_SHARED_TOP_P, "PROXY_REGISTRY_LOCK", None) or threading.Lock()
_PROXY_REGISTRY: Dict[Tuple[str, str], PassiveTopPProxy] = (
    getattr(_SHARED_TOP_P, "PROXY_REGISTRY", None) if _SHARED_TOP_P is not None else {}
)


def _rebind_existing_proxies() -> int:
    """Rebind live PassiveTopPProxy singletons in shared registry to the current reloaded class.

    Hot-reloading `top_p_monitor` replaces the class object while keeping singleton proxy
    instances alive inside `_relay_shared_state.PROXY_REGISTRY`. Rebinding `__class__` lets
    new AND already-running tasks pick up `record_observation` fixes immediately without
    dropping sockets or changing loopback ports.
    """
    rebound = 0
    with _PROXY_REGISTRY_LOCK:
        for proxy in list(_PROXY_REGISTRY.values()):
            if (
                proxy is not None
                and type(proxy) is not PassiveTopPProxy
                and type(proxy).__name__ == "PassiveTopPProxy"
                and getattr(proxy, "listen_port", 0) > 0
            ):
                try:
                    proxy.__class__ = PassiveTopPProxy
                    rebound += 1
                except TypeError:
                    pass
    return rebound


def get_or_start_proxy(upstream_base_url: str, state_root: Path) -> Optional[PassiveTopPProxy]:
    """Lazily start or reuse one local passive Top-P sniffer proxy per (upstream_base_url, state_root)."""
    clean_url = (upstream_base_url or "").strip().rstrip("/")
    if not clean_url or not (clean_url.startswith("http://") or clean_url.startswith("https://")):
        return None
    # Never wrap our own loopback proxy twice
    parsed = urlsplit(clean_url)
    if parsed.hostname in ("127.0.0.1", "localhost") and "/__relay_tid/" in parsed.path:
        return None

    key = (clean_url, os.path.normcase(str(state_root.resolve())))
    with _PROXY_REGISTRY_LOCK:
        existing = _PROXY_REGISTRY.get(key)
        if existing is not None and existing.listen_port > 0:
            if type(existing) is not PassiveTopPProxy and type(existing).__name__ == "PassiveTopPProxy":
                try:
                    existing.__class__ = PassiveTopPProxy
                except TypeError:
                    pass
            return existing
        proxy = PassiveTopPProxy(clean_url, state_root)
        proxy.start()
        _PROXY_REGISTRY[key] = proxy
        return proxy


_rebind_existing_proxies()


def shutdown_all_proxies() -> None:
    with _PROXY_REGISTRY_LOCK:
        proxies = list(_PROXY_REGISTRY.values())
        _PROXY_REGISTRY.clear()
    for p in proxies:
        try:
            p.stop()
        except Exception:
            pass
