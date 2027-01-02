"""Read-only official Pirten `/v1/session/status` calibration client.

Provides throttled, fail-safe server-side usage & limit lookups that mirror the
contract of the official `pirten-handoff.ts` / `pirten-handoff.mjs` scripts:
- Endpoint: `https://api.pirten.com/v1/session/status` (configurable via settings
  or `PIRTEN_STATUS_API_URL`; automatically routed through the user's gateway/proxy)
- Query params: `model=<model>` and `protocol=gemini` for Gemini models
- Session header: `X-Opencode-Session-Id` for OpenCode, `Session-Id` for Codex
- Auth header: `Authorization: Bearer <key>` resolved read-only from env or OpenCode
  auth.json (never logged or persisted)
- Short timeout (1.5s), redirects disabled, silent fallback on any error
- Strictly conservative merge ("take stricter"): never loosens local 80% safety buffer
  or downgrades `rotate_required` back to `warn`.
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

DEFAULT_STATUS_API_ENDPOINT = "https://api.pirten.com/v1/session/status"

DEFAULT_SESSION_STATUS_CONFIG: Dict[str, Any] = {
    "enabled": True,
    "endpoint": DEFAULT_STATUS_API_ENDPOINT,
    "timeout_sec": 1.5,
    "min_step_interval": 3,
    "min_interval_sec": 10.0,
}

_VALID_HANDOFF_STATUSES = ("warn", "rotate_required")


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects, matching `redirect: 'error'` in the official scripts."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise urllib.error.HTTPError(req.full_url, code, f"Redirect blocked ({code})", headers, fp)


def normalize_session_status_config(raw: Any) -> Dict[str, Any]:
    src = raw if isinstance(raw, dict) else {}
    out = dict(DEFAULT_SESSION_STATUS_CONFIG)
    if "enabled" in src:
        out["enabled"] = bool(src.get("enabled"))
    ep = str(src.get("endpoint") or "").strip()
    if ep.startswith(("http://", "https://")):
        out["endpoint"] = ep
    else:
        out["endpoint"] = DEFAULT_STATUS_API_ENDPOINT
    try:
        out["timeout_sec"] = round(max(0.3, min(10.0, float(src.get("timeout_sec", 1.5)))), 2)
    except (TypeError, ValueError):
        out["timeout_sec"] = 1.5
    try:
        out["min_step_interval"] = max(1, min(20, int(src.get("min_step_interval", 3))))
    except (TypeError, ValueError):
        out["min_step_interval"] = 3
    try:
        out["min_interval_sec"] = round(max(0.0, min(120.0, float(src.get("min_interval_sec", 10.0)))), 1)
    except (TypeError, ValueError):
        out["min_interval_sec"] = 10.0
    return out


def resolve_status_endpoint(config: Optional[Dict[str, Any]] = None) -> str:
    env_ep = str(os.environ.get("PIRTEN_STATUS_API_URL") or "").strip()
    if env_ep.startswith(("http://", "https://")):
        return env_ep
    cfg = normalize_session_status_config(config)
    return str(cfg["endpoint"])


def _read_opencode_auth_key(provider_hint: Optional[str]) -> str:
    home = os.environ.get("HOME") or os.environ.get("USERPROFILE") or ""
    xdg = os.environ.get("XDG_DATA_HOME") or (str(Path(home) / ".local" / "share") if home else "")
    if not xdg:
        return ""
    auth_file = Path(xdg) / "opencode" / "auth.json"
    if not auth_file.is_file():
        return ""
    try:
        data = json.loads(auth_file.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return ""
    if not isinstance(data, dict):
        return ""
    candidates = []
    if isinstance(provider_hint, str) and provider_hint.strip():
        candidates.append(provider_hint.strip())
    if "pirten" not in candidates:
        candidates.append("pirten")
    for name in candidates:
        entry = data.get(name)
        if isinstance(entry, dict):
            key = str(entry.get("key") or "").strip()
            if key:
                return key
    return ""


def _read_env_or_windows_user_env(name: str) -> str:
    """Read env var from current process, falling back to Windows HKCU\\Environment for zero-restart pickup."""
    val = str(os.environ.get(name) or "").strip()
    if val:
        return val
    if os.name != "nt":
        return ""
    try:
        import winreg  # type: ignore[import-not-found]

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            raw, _ = winreg.QueryValueEx(key, name)
            return str(raw or "").strip()
    except OSError:
        return ""


def resolve_status_api_key(
    *,
    provider_hint: Optional[str] = None,
    is_gemini: bool = False,
) -> str:
    """Resolve API key strictly in memory (env or OpenCode auth.json); never log or store.

    Gemini uses an independent Pirten group key, so prefer `PIRTEN_GEMINI_API_KEY`,
    then OpenCode `auth.json` / `GEMINI_API_KEY`, falling back to `PIRTEN_API_KEY`.
    """
    if is_gemini:
        gem_pirten = _read_env_or_windows_user_env("PIRTEN_GEMINI_API_KEY")
        if gem_pirten:
            return gem_pirten
        oc_key = _read_opencode_auth_key(provider_hint)
        if oc_key:
            return oc_key
        gem_env = _read_env_or_windows_user_env("GEMINI_API_KEY")
        if gem_env:
            return gem_env
        return _read_env_or_windows_user_env("PIRTEN_API_KEY")

    env_key = _read_env_or_windows_user_env("PIRTEN_API_KEY")
    if env_key:
        return env_key
    oc_key = _read_opencode_auth_key(provider_hint)
    if oc_key:
        return oc_key
    return _read_env_or_windows_user_env("OPENAI_API_KEY")


def build_status_request_url(
    endpoint: str,
    *,
    model_name: Optional[str] = None,
    is_gemini: bool = False,
) -> str:
    parts = urllib.parse.urlsplit(endpoint)
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=False)
    existing_keys = {k for k, _ in query}
    model_clean = str(model_name or "").strip()
    if model_clean and "model" not in existing_keys:
        # Strip provider wrapper prefix like "magpie-gemini/pirten-gemini/..." for cleaner matching
        query.append(("model", model_clean.rsplit("/", 1)[-1]))
    if is_gemini and "protocol" not in existing_keys:
        query.append(("protocol", "gemini"))
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(query), "")
    )


def _pos_int(val: Any) -> Optional[int]:
    if isinstance(val, bool):
        return None
    try:
        n = int(val)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def _nonneg_int(val: Any) -> Optional[int]:
    if isinstance(val, bool):
        return None
    try:
        n = int(val)
    except (TypeError, ValueError):
        return None
    return n if n >= 0 else None


def parse_status_response(raw: Any) -> Optional[Dict[str, Any]]:
    """Validate and normalize the JSON payload from `/v1/session/status`."""
    if not isinstance(raw, dict):
        return None
    warn_pct: Optional[float] = None
    if "warn_pct" in raw and not isinstance(raw.get("warn_pct"), bool):
        try:
            wp = float(raw["warn_pct"])
            if 1.0 <= wp <= 99.0:
                warn_pct = wp
        except (TypeError, ValueError):
            pass

    limits_out: Dict[str, int] = {}
    raw_limits = raw.get("limits")
    if isinstance(raw_limits, dict):
        for key in ("turns", "calls", "input_tokens", "min_assistant_turns", "min_user_turns"):
            val = _pos_int(raw_limits.get(key))
            if val is not None:
                limits_out[key] = val

    session_out: Dict[str, Any] = {}
    raw_session = raw.get("session")
    if isinstance(raw_session, dict):
        for key in ("turns_used", "user_turns_used", "calls_used", "input_tokens_used"):
            val = _nonneg_int(raw_session.get(key))
            if val is not None:
                session_out[key] = val
        hs = str(raw_session.get("handoff_status") or "").strip().lower()
        if hs in _VALID_HANDOFF_STATUSES:
            session_out["handoff_status"] = hs

    if warn_pct is None and not limits_out and not session_out:
        return None

    return {
        "warn_pct": warn_pct,
        "limits": limits_out,
        "session": session_out,
    }


def _default_fetch_json(url: str, headers: Dict[str, str], timeout_sec: float) -> Optional[Dict[str, Any]]:
    req = urllib.request.Request(url, headers=headers, method="GET")
    opener = urllib.request.build_opener(_NoRedirectHandler())
    with opener.open(req, timeout=timeout_sec) as resp:
        status = int(getattr(resp, "status", 0) or resp.getcode() or 0)
        if not (200 <= status < 300):
            return None
        body = resp.read(65536)
    data = json.loads(body.decode("utf-8", errors="replace"))
    return data if isinstance(data, dict) else None


class PirtenStatusClient:
    """Thread-safe throttled cache client for `/v1/session/status`."""

    def __init__(self, fetcher: Any = None, clock: Any = None) -> None:
        self._fetcher = fetcher or _default_fetch_json
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._cache: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
        self.last_error: Optional[str] = None

    def query(
        self,
        *,
        session_id: str,
        backend: str = "codex",
        model_name: Optional[str] = None,
        provider_hint: Optional[str] = None,
        is_gemini: bool = False,
        step_index: int = 1,
        approaching: bool = False,
        config: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        cfg = normalize_session_status_config(config)
        if not cfg["enabled"]:
            return None
        sid = str(session_id or "").strip()
        if not sid:
            return None
        be = str(backend or "codex").strip().lower()
        model_clean = str(model_name or "").strip()
        cache_key = (be, sid, model_clean)
        now = float(self._clock())

        with self._lock:
            entry = self._cache.get(cache_key)
            if entry is not None:
                elapsed = now - float(entry.get("fetched_at") or 0.0)
                min_interval = float(cfg["min_interval_sec"])
                step_due = (max(1, int(step_index)) % int(cfg["min_step_interval"])) == 1
                should_refresh = (approaching and elapsed >= min(3.0, min_interval)) or (
                    step_due and elapsed >= min_interval
                )
                if not should_refresh:
                    return entry.get("data")

        api_key = resolve_status_api_key(provider_hint=provider_hint, is_gemini=is_gemini)
        if not api_key:
            with self._lock:
                self.last_error = "missing_api_key"
                return self._cache.get(cache_key, {}).get("data")

        endpoint = resolve_status_endpoint(cfg)
        url = build_status_request_url(endpoint, model_name=model_clean, is_gemini=is_gemini)
        session_header = "X-Opencode-Session-Id" if be == "opencode" else "Session-Id"
        headers = {
            "Authorization": f"Bearer {api_key}",
            session_header: sid,
            "Accept": "application/json",
        }

        parsed: Optional[Dict[str, Any]] = None
        err_tag: Optional[str] = None
        try:
            raw = self._fetcher(url, headers, float(cfg["timeout_sec"]))
            parsed = parse_status_response(raw)
            if parsed is None:
                err_tag = "empty_or_invalid"
        except urllib.error.HTTPError as exc:
            err_tag = f"http_{exc.code}"
        except Exception:
            err_tag = "network_error"

        with self._lock:
            self.last_error = err_tag
            if parsed is not None:
                prev = (self._cache.get(cache_key) or {}).get("data") or {}
                prev_hs = str((prev.get("session") or {}).get("handoff_status") or "")
                new_hs = str((parsed.get("session") or {}).get("handoff_status") or "")
                # Never downgrade rotate_required back to warn within the same session
                if prev_hs == "rotate_required" and new_hs != "rotate_required":
                    parsed["session"]["handoff_status"] = "rotate_required"
                self._cache[cache_key] = {"fetched_at": now, "data": parsed}
                return parsed
            return (self._cache.get(cache_key) or {}).get("data")


def merge_session_status_policy(
    cp: Dict[str, Any],
    status_data: Optional[Dict[str, Any]],
    *,
    assistant_turns: int,
    effective_calls: int,
    context_tokens: int,
    gw_handoff_status: str = "",
) -> Tuple[int, int, int, str, Dict[str, Any]]:
    """Conservatively merge `/v1/session/status` into local counters & policy.

    Always takes the stricter side:
    - Used counts: `max(local_used, api_used)`
    - Hard caps: `min(local_cap, api_cap)` when API reports positive limit
    - Warn ratio: `min(local_warn_ratio, api_warn_pct / 100)` (never loosens local buffer)
    - Handoff status: `rotate_required` > `warn` > `""`
    """
    merged_cp = dict(cp)
    merged_turns = int(assistant_turns)
    merged_calls = int(effective_calls)
    merged_ctx = int(context_tokens)
    merged_hs = str(gw_handoff_status or "").strip().lower()
    if merged_hs not in _VALID_HANDOFF_STATUSES:
        merged_hs = ""

    if not isinstance(status_data, dict):
        return merged_turns, merged_calls, merged_ctx, merged_hs, merged_cp

    sess = status_data.get("session") if isinstance(status_data.get("session"), dict) else {}
    if isinstance(sess.get("turns_used"), int):
        merged_turns = max(merged_turns, sess["turns_used"])
    if isinstance(sess.get("calls_used"), int):
        merged_calls = max(merged_calls, sess["calls_used"])
    if isinstance(sess.get("input_tokens_used"), int):
        merged_ctx = max(merged_ctx, sess["input_tokens_used"])

    api_hs = str(sess.get("handoff_status") or "").strip().lower()
    if api_hs == "rotate_required":
        merged_hs = "rotate_required"
    elif api_hs == "warn" and merged_hs != "rotate_required":
        merged_hs = "warn"

    limits = status_data.get("limits") if isinstance(status_data.get("limits"), dict) else {}
    warn_pct = status_data.get("warn_pct")
    api_ratio = (float(warn_pct) / 100.0) if isinstance(warn_pct, (int, float)) and 1.0 <= float(warn_pct) <= 99.0 else None

    def _tighten(hard_key: str, int_key: str, steer_key: str, api_cap: Optional[int]) -> None:
        if not isinstance(api_cap, int) or api_cap <= 0:
            return
        local_hard = int(merged_cp.get(hard_key) or api_cap)
        eff_hard = min(local_hard, api_cap)
        merged_cp[hard_key] = eff_hard

        local_steer = int(merged_cp.get(steer_key) or eff_hard)
        local_ratio = (local_steer / local_hard) if local_hard > 0 else 0.8
        eff_ratio = min(local_ratio, api_ratio) if api_ratio is not None else local_ratio
        eff_steer = min(local_steer, max(1, int(eff_hard * eff_ratio)))
        merged_cp[steer_key] = eff_steer

        local_int = int(merged_cp.get(int_key) or eff_hard)
        eff_int = min(local_int, max(eff_steer, int(eff_hard * 0.95)))
        merged_cp[int_key] = eff_int

    _tighten("hard_max_turns", "hard_interrupt_turns", "steer_handoff_turns", limits.get("turns"))
    _tighten("hard_max_calls", "hard_interrupt_calls", "steer_handoff_calls", limits.get("calls"))
    _tighten(
        "hard_max_context_tokens",
        "hard_interrupt_context_tokens",
        "steer_context_tokens",
        limits.get("input_tokens"),
    )

    return merged_turns, merged_calls, merged_ctx, merged_hs, merged_cp
