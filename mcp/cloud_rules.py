"""Dynamic cloud rules auto-pull, strict validation, and zero-restart hot-reload overlay.

Architecture:
- Single Source of Truth in cloud (default: GitHub `rules/cloud_rules.json` + jsDelivr fallback CDN,
  or any custom HTTP/HTTPS/file URL configured in `settings.cloud_rules.urls`).
- Conditional polling with `If-None-Match` (ETag) / `If-Modified-Since` so unchanged polls return
  HTTP 304 with near-zero bandwidth and zero disk churn.
- Strict allowlist + sanity bounds + monotonic invariants + secret-guard validation:
  cloud updates can ONLY adjust operational gateway limits (`thresholds`,
  `provider_compaction_profiles`, sanitized `prompt_rules`), and can NEVER alter security/sandbox/
  SMTP/permission/secret-guard settings or execute code.
- Atomic cache writes (`<STATE_ROOT>/cloud_rules_cache.json`) + mtime-indexed in-memory cache:
  new tasks AND already-running long tasks pick up updated limits automatically with zero restart.
"""

from __future__ import annotations

import copy
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from castor_platform import file_lock, read_json_file, replace_file
from relay_guards import scan_secret_risks

SCHEMA_VERSION = 1
MAX_CLOUD_PAYLOAD_BYTES = 131072  # 128 KB hard cap

DEFAULT_CLOUD_RULES_URLS: Tuple[str, ...] = (
    "https://raw.githubusercontent.com/CX330J/codex-relay-castor-public/main/rules/cloud_rules.json",
    "https://cdn.jsdelivr.net/gh/CX330J/codex-relay-castor-public@main/rules/cloud_rules.json",
)

DEFAULT_CLOUD_RULES_CONFIG: Dict[str, Any] = {
    "enabled": True,
    "apply_mode": "overlay",  # overlay (云端规则动态覆盖默认值与旧配置) | fallback_only | off
    "urls": list(DEFAULT_CLOUD_RULES_URLS),
    "poll_interval_sec": 300,  # 每 5 分钟后台低开销条件拉取一次（304 零解析）
    "timeout_sec": 8,
    "auth_token_env": "",  # 可选：私有仓库/自建端点 Bearer Token 环境变量名（绝不存明文）
    "pinned_fields": [],  # 可选：用户手动锁定的字段路径（如 "thresholds.steer_handoff_turns"），不受云端覆盖
}

# Strict numeric bounds for allowlisted threshold keys
_THRESHOLD_INT_BOUNDS: Dict[str, Tuple[int, int]] = {
    "min_user_turns": (1, 10),
    "min_assistant_turns": (5, 80),
    "steer_handoff_turns": (20, 400),
    "hard_interrupt_turns": (25, 480),
    "hard_max_turns": (30, 500),
    "steer_handoff_calls": (20, 500),
    "hard_interrupt_calls": (25, 580),
    "hard_max_calls": (30, 600),
    "steer_context_tokens": (64000, 3600000),
    "hard_interrupt_context_tokens": (80000, 3900000),
    "hard_max_context_tokens": (100000, 4000000),
    "golden_bonus_min_turns": (10, 400),
    "golden_bonus_max_turns": (20, 500),
    "max_min_turn_followups": (1, 10),
}

_PROFILE_INT_BOUNDS: Dict[str, Tuple[int, int]] = {
    "context_window": (64000, 4000000),
    "steer_context_tokens": (64000, 3600000),
    "hard_interrupt_context_tokens": (80000, 3900000),
    "auto_compact_token_limit": (64000, 3800000),
    "compaction_redline_tokens": (80000, 3950000),
    "steer_handoff_turns": (20, 400),
    "hard_interrupt_turns": (25, 480),
    "hard_max_turns": (30, 500),
    "steer_handoff_calls": (20, 500),
    "hard_interrupt_calls": (25, 580),
    "hard_max_calls": (30, 600),
}

_REVISION_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
_PROFILE_KEY_RE = re.compile(r"^[A-Za-z0-9._-]{1,48}$")

_CACHE_LOCK = threading.Lock()
_MEMORY_CACHE: Dict[str, Tuple[Any, Optional[Dict[str, Any]], str]] = {}


def _utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def default_bundled_rules_path() -> Path:
    """Locate bundled `rules/cloud_rules.json` relative to `mcp/cloud_rules.py`."""
    return Path(__file__).resolve().parent.parent / "rules" / "cloud_rules.json"


def cache_file_path(state_root: Path) -> Path:
    return Path(state_root) / "cloud_rules_cache.json"


def sync_state_path(state_root: Path) -> Path:
    return Path(state_root) / "cloud_rules_sync_state.json"


def _atomic_write_json(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        replace_file(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _stat_sig(path: Path) -> Optional[Tuple[int, int]]:
    try:
        st = path.stat()
        return (int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return None


def _check_clean_text(text: Any, *, field_name: str, max_len: int, errors: List[str]) -> str:
    if not isinstance(text, str):
        errors.append(f"{field_name} 必须是字符串")
        return ""
    cleaned = " ".join(text.strip().split())
    if len(cleaned) > max_len:
        errors.append(f"{field_name} 长度超过上限 ({len(cleaned)} > {max_len})")
        return ""
    if cleaned and scan_secret_risks(cleaned):
        errors.append(f"{field_name} 包含疑似密钥/凭据格式，已拒绝")
        return ""
    return cleaned


def validate_cloud_rules_payload(raw: Any) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """Strictly validate and sanitize a cloud_rules.json payload.

    Returns `(sanitized_dict, errors)`. If `errors` is non-empty, `sanitized_dict` is `None`.
    Unknown / disallowed top-level keys are never copied into the output.
    """
    errors: List[str] = []
    if not isinstance(raw, dict):
        return None, ["根节点必须是 JSON 对象"]

    ver = raw.get("schema_version")
    if ver != SCHEMA_VERSION or isinstance(ver, bool):
        errors.append(f"schema_version 必须为 {SCHEMA_VERSION}（当前：{ver!r}）")

    rev = raw.get("revision")
    if not isinstance(rev, str) or not _REVISION_RE.fullmatch(rev.strip()):
        errors.append("revision 必须是 1~64 位合法标识（仅允许字母/数字/._:-）")
        rev_clean = ""
    else:
        rev_clean = rev.strip()

    updated_at = ""
    if "updated_at" in raw and raw["updated_at"] is not None:
        updated_at = _check_clean_text(raw["updated_at"], field_name="updated_at", max_len=64, errors=errors)
    announced_at = ""
    if "announced_at" in raw and raw["announced_at"] is not None:
        announced_at = _check_clean_text(raw["announced_at"], field_name="announced_at", max_len=64, errors=errors)
    source_summary = ""
    if "source_summary" in raw and raw["source_summary"] is not None:
        source_summary = _check_clean_text(raw["source_summary"], field_name="source_summary", max_len=400, errors=errors)

    # Validate allowlisted thresholds
    raw_th = raw.get("thresholds")
    sanitized_th: Dict[str, Any] = {}
    if not isinstance(raw_th, dict) or not raw_th:
        errors.append("thresholds 必须是非空对象")
    else:
        for key, (lo, hi) in _THRESHOLD_INT_BOUNDS.items():
            if key not in raw_th or raw_th[key] is None:
                continue
            val = raw_th[key]
            if isinstance(val, bool) or not isinstance(val, int):
                errors.append(f"thresholds.{key} 必须是整数（当前：{val!r}）")
                continue
            if val < lo or val > hi:
                errors.append(f"thresholds.{key}={val} 超出安全范围 [{lo}, {hi}]")
                continue
            sanitized_th[key] = val

        if "handoff_warn_ratio" in raw_th and raw_th["handoff_warn_ratio"] is not None:
            ratio = raw_th["handoff_warn_ratio"]
            if isinstance(ratio, bool) or not isinstance(ratio, (int, float)):
                errors.append(f"thresholds.handoff_warn_ratio 必须是数字（当前：{ratio!r}）")
            else:
                rf = round(float(ratio), 4)
                if rf < 0.5 or rf > 0.98:
                    errors.append(f"thresholds.handoff_warn_ratio={rf} 超出安全范围 [0.5, 0.98]")
                else:
                    sanitized_th["handoff_warn_ratio"] = rf

        if not sanitized_th:
            errors.append("thresholds 未包含任何受支持的白名单字段")

        # Monotonic invariant checks
        def _lt(a: str, b: str) -> None:
            if a in sanitized_th and b in sanitized_th and not (sanitized_th[a] < sanitized_th[b]):
                errors.append(f"阈值单调性校验失败：thresholds.{a}({sanitized_th[a]}) 必须小于 thresholds.{b}({sanitized_th[b]})")

        def _le(a: str, b: str) -> None:
            if a in sanitized_th and b in sanitized_th and not (sanitized_th[a] <= sanitized_th[b]):
                errors.append(f"阈值单调性校验失败：thresholds.{a}({sanitized_th[a]}) 不能大于 thresholds.{b}({sanitized_th[b]})")

        _lt("min_assistant_turns", "steer_handoff_turns")
        _lt("steer_handoff_turns", "hard_interrupt_turns")
        _le("hard_interrupt_turns", "hard_max_turns")
        _lt("steer_handoff_turns", "hard_max_turns")

        _lt("steer_handoff_calls", "hard_interrupt_calls")
        _le("hard_interrupt_calls", "hard_max_calls")
        _lt("steer_handoff_calls", "hard_max_calls")

        _lt("steer_context_tokens", "hard_interrupt_context_tokens")
        _le("hard_interrupt_context_tokens", "hard_max_context_tokens")
        _lt("steer_context_tokens", "hard_max_context_tokens")

        _le("golden_bonus_min_turns", "golden_bonus_max_turns")
        _le("golden_bonus_max_turns", "hard_max_turns")

    # Validate allowlisted provider_compaction_profiles (optional)
    sanitized_profiles: Dict[str, Dict[str, Any]] = {}
    raw_profiles = raw.get("provider_compaction_profiles")
    if raw_profiles is not None:
        if not isinstance(raw_profiles, dict):
            errors.append("provider_compaction_profiles 必须是对象")
        else:
            for pkey, pval in raw_profiles.items():
                if not isinstance(pkey, str) or not _PROFILE_KEY_RE.fullmatch(pkey.strip()):
                    errors.append(f"provider_compaction_profiles 键名非法：{pkey!r}")
                    continue
                if not isinstance(pval, dict):
                    errors.append(f"provider_compaction_profiles.{pkey} 必须是对象")
                    continue
                clean_p: Dict[str, Any] = {}
                if "supports_compaction" in pval and pval["supports_compaction"] is not None:
                    if not isinstance(pval["supports_compaction"], bool):
                        errors.append(f"provider_compaction_profiles.{pkey}.supports_compaction 必须是布尔值")
                    else:
                        clean_p["supports_compaction"] = pval["supports_compaction"]
                for fkey, (lo, hi) in _PROFILE_INT_BOUNDS.items():
                    if fkey not in pval or pval[fkey] is None:
                        continue
                    fval = pval[fkey]
                    if isinstance(fval, bool) or not isinstance(fval, int):
                        errors.append(f"provider_compaction_profiles.{pkey}.{fkey} 必须是整数")
                        continue
                    if fval < lo or fval > hi:
                        errors.append(f"provider_compaction_profiles.{pkey}.{fkey}={fval} 超出安全范围 [{lo}, {hi}]")
                        continue
                    clean_p[fkey] = fval

                # Per-profile monotonic invariants
                cw = clean_p.get("context_window")
                sc = clean_p.get("steer_context_tokens")
                hc = clean_p.get("hard_interrupt_context_tokens")
                ac = clean_p.get("auto_compact_token_limit")
                cr = clean_p.get("compaction_redline_tokens")
                if sc is not None and hc is not None and not (sc < hc):
                    errors.append(f"profile.{pkey}: steer_context_tokens({sc}) 必须小于 hard_interrupt_context_tokens({hc})")
                if hc is not None and cw is not None and not (hc <= cw):
                    errors.append(f"profile.{pkey}: hard_interrupt_context_tokens({hc}) 不能大于 context_window({cw})")
                if sc is not None and cw is not None and not (sc < cw):
                    errors.append(f"profile.{pkey}: steer_context_tokens({sc}) 必须小于 context_window({cw})")
                if ac is not None and cr is not None and not (ac < cr):
                    errors.append(f"profile.{pkey}: auto_compact_token_limit({ac}) 必须小于 compaction_redline_tokens({cr})")
                if cr is not None and cw is not None and not (cr <= cw):
                    errors.append(f"profile.{pkey}: compaction_redline_tokens({cr}) 不能大于 context_window({cw})")
                st = clean_p.get("steer_handoff_turns")
                ht = clean_p.get("hard_interrupt_turns")
                mt = clean_p.get("hard_max_turns")
                if st is not None and ht is not None and not (st < ht):
                    errors.append(f"profile.{pkey}: steer_handoff_turns({st}) 必须小于 hard_interrupt_turns({ht})")
                if ht is not None and mt is not None and not (ht <= mt):
                    errors.append(f"profile.{pkey}: hard_interrupt_turns({ht}) 不能大于 hard_max_turns({mt})")
                scl = clean_p.get("steer_handoff_calls")
                hcl = clean_p.get("hard_interrupt_calls")
                mcl = clean_p.get("hard_max_calls")
                if scl is not None and hcl is not None and not (scl < hcl):
                    errors.append(f"profile.{pkey}: steer_handoff_calls({scl}) 必须小于 hard_interrupt_calls({hcl})")
                if hcl is not None and mcl is not None and not (hcl <= mcl):
                    errors.append(f"profile.{pkey}: hard_interrupt_calls({hcl}) 不能大于 hard_max_calls({mcl})")
                if clean_p:
                    sanitized_profiles[pkey.strip()] = clean_p

    # Validate sanitized prompt_rules (optional)
    sanitized_prompt_rules: Dict[str, Any] = {}
    raw_pr = raw.get("prompt_rules")
    if raw_pr is not None:
        if not isinstance(raw_pr, dict):
            errors.append("prompt_rules 必须是对象")
        else:
            if "golden_bonus_note" in raw_pr and raw_pr["golden_bonus_note"] is not None:
                note = _check_clean_text(
                    raw_pr["golden_bonus_note"],
                    field_name="prompt_rules.golden_bonus_note",
                    max_len=200,
                    errors=errors,
                )
                if note:
                    sanitized_prompt_rules["golden_bonus_note"] = note
            for list_key, max_items in (("extra_notes", 6), ("advisories", 4)):
                if list_key not in raw_pr or raw_pr[list_key] is None:
                    continue
                items = raw_pr[list_key]
                if not isinstance(items, list):
                    errors.append(f"prompt_rules.{list_key} 必须是字符串数组")
                    continue
                if len(items) > max_items:
                    errors.append(f"prompt_rules.{list_key} 最多允许 {max_items} 条（当前：{len(items)}）")
                    continue
                clean_list: List[str] = []
                for idx, item in enumerate(items):
                    cleaned = _check_clean_text(
                        item,
                        field_name=f"prompt_rules.{list_key}[{idx}]",
                        max_len=240,
                        errors=errors,
                    )
                    if cleaned:
                        clean_list.append(cleaned)
                sanitized_prompt_rules[list_key] = clean_list

    if errors:
        return None, errors

    sanitized: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "revision": rev_clean,
        "updated_at": updated_at or _utc_now(),
        "announced_at": announced_at,
        "source_summary": source_summary,
        "thresholds": sanitized_th,
        "provider_compaction_profiles": sanitized_profiles,
        "prompt_rules": sanitized_prompt_rules,
    }
    return sanitized, []


def normalize_cloud_rules_config(raw: Any) -> Dict[str, Any]:
    cfg = copy.deepcopy(DEFAULT_CLOUD_RULES_CONFIG)
    if not isinstance(raw, dict):
        return cfg
    cfg["enabled"] = bool(raw.get("enabled", cfg["enabled"]))
    mode = str(raw.get("apply_mode") or cfg["apply_mode"]).strip().lower()
    cfg["apply_mode"] = mode if mode in ("overlay", "fallback_only", "off") else "overlay"

    raw_urls = raw.get("urls")
    if isinstance(raw_urls, str):
        raw_urls = [line.strip() for line in re.split(r"[\r\n,]+", raw_urls) if line.strip()]
    if isinstance(raw_urls, list):
        clean_urls: List[str] = []
        for u in raw_urls:
            if isinstance(u, str):
                s = u.strip()
                if s and (s.startswith("https://") or s.startswith("http://") or s.startswith("file://")):
                    if s not in clean_urls:
                        clean_urls.append(s)
        if clean_urls:
            cfg["urls"] = clean_urls[:6]

    try:
        cfg["poll_interval_sec"] = max(60, min(86400, int(raw.get("poll_interval_sec", cfg["poll_interval_sec"]))))
    except (TypeError, ValueError):
        cfg["poll_interval_sec"] = int(DEFAULT_CLOUD_RULES_CONFIG["poll_interval_sec"])

    try:
        cfg["timeout_sec"] = max(2, min(30, int(raw.get("timeout_sec", cfg["timeout_sec"]))))
    except (TypeError, ValueError):
        cfg["timeout_sec"] = int(DEFAULT_CLOUD_RULES_CONFIG["timeout_sec"])

    env_name = str(raw.get("auth_token_env") or "").strip()
    cfg["auth_token_env"] = env_name if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", env_name) else ""

    raw_pins = raw.get("pinned_fields")
    if isinstance(raw_pins, str):
        raw_pins = [p.strip() for p in raw_pins.replace("，", ",").split(",") if p.strip()]
    if isinstance(raw_pins, list):
        cfg["pinned_fields"] = [
            str(p).strip()
            for p in raw_pins
            if isinstance(p, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", p.strip())
        ][:40]
    else:
        cfg["pinned_fields"] = []
    return cfg


def invalidate_memory_cache(state_root: Optional[Path] = None) -> None:
    with _CACHE_LOCK:
        if state_root is None:
            _MEMORY_CACHE.clear()
        else:
            _MEMORY_CACHE.pop(str(Path(state_root).resolve()), None)


def _read_validated_file(path: Path) -> Optional[Dict[str, Any]]:
    if not path.is_file():
        return None
    try:
        raw = read_json_file(path)
    except Exception:
        return None
    sanitized, errors = validate_cloud_rules_payload(raw)
    if errors or sanitized is None:
        return None
    return sanitized


def load_active_cloud_rules(
    state_root: Path,
    *,
    bundled_path: Optional[Path] = None,
) -> Tuple[Optional[Dict[str, Any]], str]:
    """Return `(sanitized_rules, source_kind)` using fast mtime-indexed caching.

    `source_kind` is one of: `"remote_cache"`, `"bundled_fallback"`, `"none"`.
    """
    root = Path(state_root).resolve()
    c_path = cache_file_path(root)
    b_path = Path(bundled_path).resolve() if bundled_path is not None else default_bundled_rules_path()
    sig = (_stat_sig(c_path), _stat_sig(b_path))
    cache_key = str(root)

    with _CACHE_LOCK:
        cached = _MEMORY_CACHE.get(cache_key)
        if cached is not None and cached[0] == sig:
            return (copy.deepcopy(cached[1]) if cached[1] is not None else None), cached[2]

    rules = _read_validated_file(c_path)
    source = "remote_cache"
    if rules is None:
        rules = _read_validated_file(b_path)
        source = "bundled_fallback" if rules is not None else "none"

    with _CACHE_LOCK:
        _MEMORY_CACHE[cache_key] = (sig, copy.deepcopy(rules) if rules is not None else None, source)
    return rules, source


def _is_pinned(pinned: set[str], section: str, key: str, subkey: Optional[str] = None) -> bool:
    if section in pinned or f"{section}.{key}" in pinned:
        return True
    if subkey is not None and f"{section}.{key}.{subkey}" in pinned:
        return True
    return False


def apply_cloud_rules_overlay(
    settings: Dict[str, Any],
    state_root: Path,
    *,
    bundled_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Apply active cloud rules onto normalized settings without mutating `settings.json`."""
    out = copy.deepcopy(settings)
    cfg = normalize_cloud_rules_config(out.get("cloud_rules"))
    out["cloud_rules"] = cfg
    if not cfg["enabled"] or cfg["apply_mode"] == "off":
        out["_active_cloud_rules"] = None
        return out

    rules, source = load_active_cloud_rules(state_root, bundled_path=bundled_path)
    if not rules:
        out["_active_cloud_rules"] = None
        return out

    pinned = set(cfg.get("pinned_fields") or [])
    # Only a genuinely synced remote cache actively overlays local settings.json values.
    # When falling back to bundled rules/cloud_rules.json (offline/test before first remote sync),
    # DEFAULT_SETTINGS already provides the matching defaults, so explicit local/test overrides in
    # settings.json are preserved untouched.
    if cfg["apply_mode"] == "overlay" and source == "remote_cache":
        # Overlay thresholds
        th = out.setdefault("thresholds", {})
        for k, v in (rules.get("thresholds") or {}).items():
            if not _is_pinned(pinned, "thresholds", k):
                th[k] = v

        # Overlay provider_compaction_profiles
        profs = out.setdefault("provider_compaction_profiles", {})
        for pkey, pval in (rules.get("provider_compaction_profiles") or {}).items():
            if _is_pinned(pinned, "provider_compaction_profiles", pkey):
                continue
            target = profs.setdefault(pkey, {}) if isinstance(profs.get(pkey), dict) else {}
            if not isinstance(profs.get(pkey), dict):
                profs[pkey] = target
            for fk, fv in pval.items():
                if not _is_pinned(pinned, "provider_compaction_profiles", pkey, fk):
                    target[fk] = fv

    out["_active_cloud_rules"] = {
        "revision": rules.get("revision"),
        "updated_at": rules.get("updated_at"),
        "announced_at": rules.get("announced_at"),
        "source_summary": rules.get("source_summary"),
        "source": source,
        "prompt_rules": rules.get("prompt_rules") or {},
    }
    return out


def read_sync_state(state_root: Path) -> Dict[str, Any]:
    path = sync_state_path(state_root)
    if not path.is_file():
        return {}
    try:
        data = read_json_file(path)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_sync_state(state_root: Path, state: Dict[str, Any]) -> None:
    try:
        with file_lock(Path(state_root) / ".cloud_rules.lock"):
            _atomic_write_json(sync_state_path(state_root), state)
    except OSError:
        pass


def get_cloud_rules_status(
    state_root: Path,
    cloud_cfg: Optional[Dict[str, Any]] = None,
    *,
    bundled_path: Optional[Path] = None,
) -> Dict[str, Any]:
    cfg = normalize_cloud_rules_config(cloud_cfg)
    active, source = load_active_cloud_rules(state_root, bundled_path=bundled_path)
    sync_st = read_sync_state(state_root)
    return {
        "enabled": cfg["enabled"],
        "apply_mode": cfg["apply_mode"],
        "poll_interval_sec": cfg["poll_interval_sec"],
        "urls": list(cfg["urls"]),
        "active_source": source,
        "active_revision": (active or {}).get("revision"),
        "announced_at": (active or {}).get("announced_at"),
        "updated_at": (active or {}).get("updated_at"),
        "source_summary": (active or {}).get("source_summary"),
        "prompt_rules": (active or {}).get("prompt_rules") or {},
        "last_checked_at": sync_st.get("last_checked_at"),
        "last_applied_at": sync_st.get("last_applied_at"),
        "last_status": sync_st.get("last_status"),
        "last_source_url": sync_st.get("last_source_url"),
        "last_error": sync_st.get("last_error"),
        "etag": sync_st.get("etag"),
        "cache_file": str(cache_file_path(state_root)),
    }


_RAW_GH_RE = re.compile(
    r"^https://raw\.githubusercontent\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/([A-Za-z0-9._/-]+?)/(.+)$"
)


def _fetch_via_gh_api(
    url: str,
    *,
    timeout_sec: int,
    etag: Optional[str] = None,
) -> Optional[Tuple[int, bytes, Dict[str, str]]]:
    """Fallback for private GitHub repos using the official `gh api` CLI (zero plaintext tokens)."""
    m = _RAW_GH_RE.match(url.strip())
    if not m:
        return None
    gh_bin = shutil.which("gh")
    if not gh_bin:
        return None
    owner, repo, ref, rel_path = m.group(1), m.group(2), m.group(3), m.group(4)
    endpoint = f"repos/{owner}/{repo}/contents/{rel_path}?ref={urllib.parse.quote(ref, safe='')}"
    cmd = [gh_bin, "api", "-i", endpoint, "-H", "Accept: application/vnd.github.raw"]
    if etag:
        cmd.extend(["-H", f"If-None-Match: {etag}"])
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            timeout=max(5, int(timeout_sec)),
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None

    raw_out = proc.stdout or b""
    sep = b"\r\n\r\n" if b"\r\n\r\n" in raw_out else b"\n\n"
    if sep not in raw_out:
        return None
    hdr_bytes, body = raw_out.split(sep, 1)
    hdr_lines = hdr_bytes.decode("latin-1", errors="replace").splitlines()
    if not hdr_lines:
        return None
    status_match = re.search(r"\b(\d{3})\b", hdr_lines[0])
    status_code = int(status_match.group(1)) if status_match else (200 if proc.returncode == 0 else 500)
    resp_headers: Dict[str, str] = {}
    for line in hdr_lines[1:]:
        if ":" in line:
            hk, hv = line.split(":", 1)
            resp_headers[hk.strip().lower()] = hv.strip()
    if status_code == 304:
        return 304, b"", resp_headers
    if status_code != 200 or proc.returncode != 0:
        return None
    if len(body) > MAX_CLOUD_PAYLOAD_BYTES:
        raise ValueError(f"远端响应体积超过上限 ({MAX_CLOUD_PAYLOAD_BYTES} 字节)")
    return 200, body, resp_headers


def _fetch_url_bytes(
    url: str,
    *,
    timeout_sec: int,
    etag: Optional[str] = None,
    last_modified: Optional[str] = None,
    auth_token: Optional[str] = None,
    opener: Optional[Callable[[urllib.request.Request, int], Any]] = None,
) -> Tuple[int, bytes, Dict[str, str]]:
    """Fetch raw bytes from http(s):// or file:// with conditional headers and size cap."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme == "file":
        local_path = Path(urllib.request.url2pathname(parsed.path))
        if not local_path.is_file():
            raise FileNotFoundError(f"本地规则文件不存在：{local_path}")
        raw = local_path.read_bytes()
        if len(raw) > MAX_CLOUD_PAYLOAD_BYTES:
            raise ValueError(f"规则文件体积超过上限 ({len(raw)} > {MAX_CLOUD_PAYLOAD_BYTES})")
        return 200, raw, {}

    headers: Dict[str, str] = {
        "User-Agent": "codex-relay-castor/1.0 (+cloud-rules-sync)",
        "Accept": "application/json",
    }
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified
    if auth_token:
        headers["Authorization"] = f"Bearer {auth_token}"

    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        resp_ctx = opener(req, timeout_sec) if opener is not None else urllib.request.urlopen(req, timeout=timeout_sec)
        with resp_ctx as resp:
            status = int(getattr(resp, "status", 200) or 200)
            resp_headers = {str(k).lower(): str(v) for k, v in (getattr(resp, "headers", None) or {}).items()}
            body = resp.read(MAX_CLOUD_PAYLOAD_BYTES + 1)
            if len(body) > MAX_CLOUD_PAYLOAD_BYTES:
                raise ValueError(f"远端响应体积超过上限 ({MAX_CLOUD_PAYLOAD_BYTES} 字节)")
            return status, body, resp_headers
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            resp_headers = {str(k).lower(): str(v) for k, v in (exc.headers or {}).items()}
            return 304, b"", resp_headers
        # For private GitHub repos, unauthenticated raw.githubusercontent.com returns 404.
        # Seamlessly fall back to the official authenticated `gh api` CLI when available.
        if exc.code == 404 and opener is None and not auth_token:
            gh_res = _fetch_via_gh_api(url, timeout_sec=timeout_sec, etag=etag)
            if gh_res is not None:
                return gh_res
        raise


def sync_cloud_rules_once(
    state_root: Path,
    cloud_cfg: Optional[Dict[str, Any]] = None,
    *,
    force: bool = False,
    opener: Optional[Callable[[urllib.request.Request, int], Any]] = None,
    bundled_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Perform one conditional fetch across configured cloud rule URLs with atomic hot-reload."""
    root = Path(state_root).resolve()
    cfg = normalize_cloud_rules_config(cloud_cfg)
    now_ts = _utc_now()
    sync_st = read_sync_state(root)

    if not cfg["enabled"] and not force:
        return {
            "ok": True,
            "changed": False,
            "status": "disabled",
            **get_cloud_rules_status(root, cfg, bundled_path=bundled_path),
        }

    auth_token = ""
    if cfg.get("auth_token_env"):
        auth_token = str(os.environ.get(cfg["auth_token_env"]) or "").strip()

    last_errors: List[str] = []
    for url in cfg["urls"]:
        # Only send cached ETag/Last-Modified if fetching the same URL and not forced
        same_url = (not force) and (sync_st.get("last_source_url") == url)
        etag = sync_st.get("etag") if same_url else None
        last_mod = sync_st.get("last_modified") if same_url else None
        try:
            status_code, body, resp_headers = _fetch_url_bytes(
                url,
                timeout_sec=int(cfg["timeout_sec"]),
                etag=etag,
                last_modified=last_mod,
                auth_token=auth_token or None,
                opener=opener,
            )
        except Exception as exc:
            last_errors.append(f"{url}: {type(exc).__name__}: {exc}")
            continue

        if status_code == 304:
            sync_st["last_checked_at"] = now_ts
            sync_st["last_status"] = "not_modified"
            sync_st["last_error"] = None
            sync_st["last_source_url"] = url
            if resp_headers.get("etag"):
                sync_st["etag"] = resp_headers["etag"]
            _write_sync_state(root, sync_st)
            return {
                "ok": True,
                "changed": False,
                "status": "not_modified",
                **get_cloud_rules_status(root, cfg, bundled_path=bundled_path),
            }

        if status_code != 200:
            last_errors.append(f"{url}: HTTP {status_code}")
            continue

        try:
            raw_obj = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            last_errors.append(f"{url}: JSON 解析失败 ({exc})")
            continue

        sanitized, val_errors = validate_cloud_rules_payload(raw_obj)
        if val_errors or sanitized is None:
            last_errors.append(f"{url}: 规则校验失败 ({'; '.join(val_errors[:3])})")
            continue

        canonical_bytes = json.dumps(sanitized, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        digest = hashlib.sha256(canonical_bytes).hexdigest()
        c_path = cache_file_path(root)
        prev_digest = sync_st.get("content_sha256")
        changed = (digest != prev_digest) or (not c_path.is_file())

        if changed:
            with file_lock(root / ".cloud_rules.lock"):
                _atomic_write_json(c_path, sanitized)
            invalidate_memory_cache(root)
            sync_st["last_applied_at"] = now_ts

        sync_st["last_checked_at"] = now_ts
        sync_st["last_status"] = "updated" if changed else "unchanged"
        sync_st["last_error"] = None
        sync_st["last_source_url"] = url
        sync_st["active_revision"] = sanitized.get("revision")
        sync_st["content_sha256"] = digest
        if resp_headers.get("etag"):
            sync_st["etag"] = resp_headers["etag"]
        elif parsed_etag := resp_headers.get("x-etag"):
            sync_st["etag"] = parsed_etag
        else:
            sync_st.pop("etag", None)
        if resp_headers.get("last-modified"):
            sync_st["last_modified"] = resp_headers["last-modified"]
        _write_sync_state(root, sync_st)
        return {
            "ok": True,
            "changed": changed,
            "status": "updated" if changed else "unchanged",
            **get_cloud_rules_status(root, cfg, bundled_path=bundled_path),
        }

    # All URLs failed — preserve last-known-good cache cleanly!
    err_summary = " | ".join(last_errors)[:600] if last_errors else "未配置有效的云端规则 URL"
    sync_st["last_checked_at"] = now_ts
    sync_st["last_status"] = "error"
    sync_st["last_error"] = err_summary
    _write_sync_state(root, sync_st)
    return {
        "ok": False,
        "changed": False,
        "status": "error",
        "error": err_summary,
        **get_cloud_rules_status(root, cfg, bundled_path=bundled_path),
    }


def _is_temp_state_root(state_root: Path) -> bool:
    try:
        tmp_dir = Path(tempfile.gettempdir()).expanduser().resolve()
        root = Path(state_root).expanduser().resolve()
        return os.path.normcase(str(root)).startswith(os.path.normcase(str(tmp_dir)))
    except OSError:
        return False


def ensure_background_poller(
    state_root: Path,
    config_provider: Callable[[], Dict[str, Any]],
) -> Optional[threading.Thread]:
    """Start at most one daemon poller thread per process (survives `mcp_bootstrap.py` hot reloads)."""
    if os.environ.get("RELAY_CASTOR_DISABLE_CLOUD_POLL") == "1":
        return None
    if _is_temp_state_root(state_root):
        return None

    shared = sys.modules.get("_relay_shared_state")
    if shared is not None:
        if not hasattr(shared, "CLOUD_RULES_POLLER_LOCK"):
            shared.CLOUD_RULES_POLLER_LOCK = threading.Lock()
        if not hasattr(shared, "CLOUD_RULES_POLLER"):
            shared.CLOUD_RULES_POLLER = {"thread": None, "stop": threading.Event(), "state_root": None}
        lock = shared.CLOUD_RULES_POLLER_LOCK
        holder = shared.CLOUD_RULES_POLLER
    else:
        lock = _CACHE_LOCK
        holder = _FALLBACK_POLLER_HOLDER

    root_str = str(Path(state_root).resolve())
    with lock:
        existing = holder.get("thread")
        if existing is not None and existing.is_alive() and holder.get("state_root") == root_str:
            return existing
        stop_ev = threading.Event()
        holder["stop"] = stop_ev
        holder["state_root"] = root_str

        def _loop() -> None:
            # Small warm-up delay so MCP stdio initialize completes immediately
            if stop_ev.wait(2.0):
                return
            while not stop_ev.is_set():
                interval = 300
                try:
                    cfg = normalize_cloud_rules_config(config_provider())
                    interval = int(cfg.get("poll_interval_sec") or 300)
                    if cfg.get("enabled"):
                        sync_cloud_rules_once(Path(root_str), cfg, force=False)
                except Exception:
                    pass
                if stop_ev.wait(max(60, interval)):
                    break

        t = threading.Thread(target=_loop, name="relay-cloud-rules-poller", daemon=True)
        holder["thread"] = t
        t.start()
        return t


_FALLBACK_POLLER_HOLDER: Dict[str, Any] = {"thread": None, "stop": threading.Event(), "state_root": None}
