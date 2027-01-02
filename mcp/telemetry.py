"""Lightweight task metadata, settings persistence, and telemetry aggregation for Codex Relay Castor."""

from __future__ import annotations

import csv
import datetime
import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from castor_platform import file_lock, read_json_file, replace_file

TOKEN_FIELDS = (
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
    "total_tokens",
)
VERDICTS = ("accepted", "rework", "rejected", "blocked", "handoff", "quarantined")

DEFAULT_SETTINGS: Dict[str, Any] = {
    "default_cli_mode": "both",  # codex | opencode | both
    "custom_requirements": "",  # 安装向导或用户补充的自定义需求备注
    "setup_notes": "",
    "optimization_mode": "force_on",  # force_on (默认：启用插件即强制遵守轮次规则) | auto (按链接关键词) | off
    "provider_keywords": ["relay", "proxy"],
    "enable_websockets": True,  # 临时进程注入 supports_websockets + responses_websockets_v2，绝不改 config.toml
    "fast_mode": False,
    "permission_mode": "full_access",  # full_access (Windows reliable default) | workspace_write | read_only
    "execution_mode": "host_isolated",  # host_isolated | docker_sandbox
    "windows_sandbox_mode": "auto_safe",  # auto_safe (自动以 unelevated 规避 ACL Error 5 锁死) | unelevated | inherit
    "sandbox_fallback_to_guarded_full_access": True,  # 若仍遇 helper_sandbox_lock_failed 自动回退受约束 full_access
    "disable_codex_auto_compact": True,  # 兼容旧开关；开启时按 compaction_mode 注入 model_auto_compact_token_limit
    "compaction_mode": "adaptive",  # adaptive (按供应商/本地响应头/压缩实测自适应) | force_off (强制999999禁用) | force_on (强制放行原生压缩)
    "codex_auto_compact_token_limit": 235000,  # 自适应模式下 Codex 原生自动压缩阈值（235K > 225K 软停线，同时为 272K 通道留足 37K 余量）
    "provider_compaction_profiles": {
        "relay_compat": {
            "supports_compaction": True,
            "context_window": 272000,
            "auto_compact_token_limit": 235000,
            "compaction_redline_tokens": 258000,
        },
        "relay_strict": {
            "supports_compaction": False,
            "context_window": 400000,
            "steer_context_tokens": 320000,
            "hard_interrupt_context_tokens": 360000,
        },
        "gemini": {
            "supports_compaction": False,
            "context_window": 1000000,
            "steer_context_tokens": 800000,
            "hard_interrupt_context_tokens": 850000,
        },
        "neon": {
            "supports_compaction": False,
            "context_window": 1000000,
            "steer_context_tokens": 800000,
            "hard_interrupt_context_tokens": 850000,
        },
    },
    "disable_guardian_and_aux_features": True,  # 临时进程关闭 guardian_approval / guardian_reuse_parent_compaction / memories，禁止本地审核与后台副请求
    "block_auxiliary_models": True,  # 本地旁路代理直接秒拒非主模型的内置副模型请求（如 gpt-5.6-luna 标题/审核请求），绝不发往上游
    "blocked_auxiliary_models": ["gpt-5.6-luna"],  # 默认阻断的 Codex 内置裸名副模型列表（若与当前任务主模型一致则自动放行）
    "low_cpu_mode": True,  # 默认低 CPU 负载模式：最低后台优先级启动 Codex CLI 进程树并限制线程与内存
    "low_cpu_priority": "idle",  # idle (最低优先级，前台办公零感知) | below_normal
    "low_cpu_thread_limit": 2,  # 低负载模式下 RAYON/TOKIO/OMP/UV/CARGO/GOMAXPROCS 等默认线程上限
    "job_memory_limit_mb": 3072,  # Windows Job Object 单任务进程树硬内存上限 MB（0=不限，保障正常 1.6GB ArkTS 测试绝不误杀，同时封死 20GB 泄漏）
    "job_cpu_rate_percent": 35,  # Windows Job Object 单任务进程树 CPU 硬速率上限 %（0=不限，配合 IDLE 优先级既不拖慢构建又保护前台）
    "node_max_old_space_mb": 2048,  # 子进程自动注入 NODE_OPTIONS=--max-old-space-size 上限 MB（0=不限）
    "node_concurrency_limit": 4,  # 全机并发 `node` 进程闸门上限（0=不限，50 并发思考+轻量语法检查直通，重型测试同时最多 4 个）
    "adaptive_resource_scaling": True,  # 自动感知前台键鼠活跃度与剩余内存：办公时强保护、离开 3 分钟自动放宽提速、内存紧张自动刹车
    "adaptive_idle_threshold_sec": 180,  # 键鼠连续无操作超过此秒数且可用内存充足时，自动放宽并发与 CPU/内存上限
    "moderation_stall_timeout_sec": 120,  # turn/moderationMetadata 后无新事件超时秒数（检测 Guardian gpt-5.6-luna 卡死）
    "guardian_stall_max_retries": 2,  # 遭遇 Guardian 审核卡死时，自动同 worktree 重建干净新会话接续的最大重试次数
    "transient_error_max_retries": 2,  # 遭遇 Cloudflare 拦截/流断连等瞬态网关错误时自动退避自愈最大次数
    "transient_retry_backoff_sec": 15,  # 瞬态网关错误退避基准秒数（按重试次数线性递增）
    "http_429_max_retries": 2,  # 命中 429 短时限流时插件内自动退避续跑最大次数（耗尽后再转 retry_after_429）
    "http_429_backoff_sec": 30,  # 429 退避基准秒数（按重试次数线性递增）
    "status_stale_threshold_sec": 600,  # relay_status/monitor 判定进程存活但事件日志停滞（stalled）的阈值秒数
    "rpc_startup_timeout_sec": 120,  # initialize / thread/start / thread/resume 超时秒数，防高并发排队 30s 超时
    "startup_concurrency_limit": 8,  # 冷启动握手并发闸门（直连原生 codex.exe 后 50 并发秒级拉起，不影响并发推理）
    "require_git_push_before_cleanup": True,
    "auto_cleanup_worktree": True,  # 任务结束后自动清理 0 改动/失败空壳/已推送/已合入工作树（降智隔离任务受保护不删）
    "auto_cleanup_zero_change": True,  # 0 改动（如只读审查、启动失败）无需 git push 即可安全清理
    "auto_cleanup_merged_to_main": True,  # 已合入主分支且工作区干净的分支允许安全清理
    "auto_cleanup_codex_rollouts": True,  # 自动清理 ~/.codex/sessions 下超过保留期的非运行中 rollout JSONL，防止 C 盘膨胀
    "codex_rollout_retention_days": 3,  # rollout JSONL 保留天数（默认 3 天）
    "default_clean_logs": "compact",  # compact | all | none
    "auto_enforce_min_turns": True,
    "min_turn_driver": "auto",  # auto | agy_guided
    "auto_handoff": True,
    "max_auto_handoffs": 5,
    "auto_continue_partial": True,  # 末段轮次/上下文仍有余量却返回 partial 时，自动追问推进收口（不追问 blocked）
    "max_partial_followups": 2,  # 每段最多自动追问 partial 续跑次数
    "live_turn_guard": True,
    "secret_guard_mode": "auto_replace",  # auto_replace (默认：直接替换为本地示例词) | block | warn | off
    "secret_guard_replacement": "cfg_val",  # auto_replace 模式使用的简短替换词，避免 example/placeholder/长随机串
    "thresholds": {
        "min_user_turns": 2,
        "min_assistant_turns": 21,
        "steer_handoff_turns": 104,
        "hard_interrupt_turns": 120,
        "hard_max_turns": 130,
        "steer_handoff_calls": 112,
        "hard_max_calls": 140,
        "steer_context_tokens": 320000,
        "hard_interrupt_context_tokens": 360000,
        "hard_max_context_tokens": 400000,
        "max_min_turn_followups": 4,
    },
    "degradation": {
        "enabled": True,  # 被动旁路监听 top_p (0.98 vs 1.0) 与思考深度交叉监测
        "top_p_threshold": 0.999,  # 低于此值视为疑似降智（如 0.98）
        "pause_min_turns": 40,  # 命中降智后原对话运行至 40~50 轮结束
        "pause_max_turns": 50,  # 命中降智后达到此助手轮数强制 turn/interrupt 结束
        "auto_restart_immediately": True,  # 检测到降智瞬间立即并发重派同提示词新任务（不等原对话跑到 40~50 轮）
        "restart_cooldown_sec": 8,  # 连续多次降智重开时的错峰冷却基准秒数（首次 0s 秒开，第 2 次起按 8s*round 错峰避开降智节点）
        "require_min_user_turns_before_pause": True,  # 仅 pause_and_review 模式生效
        "quarantine_do_not_merge": True,  # 降智会话禁止合入主线
        "max_review_rounds": 8,  # 降智打回重开 / 多轮降智审查最大次数上限（默认 8 次）
        "on_degraded_action": "reject_and_restart",  # reject_and_restart (默认：30轮直接结束+清工作树+重开新任务) | pause_and_review | pause_only
        "shallow_reasoning_avg_threshold": 80,  # 交叉印证：单次请求平均 reasoning_tokens 低于该值记为浅思考
        "shallow_reasoning_zero_ratio": 0.5,  # 交叉印证：0 思考请求占比高于该值记为浅思考
        "provider_degradation_profiles": {
            "relay_strict": {
                "detector": "top_p",
                "enforce": True,
            },
            "relay_compat": {
                "detector": "compat_t1_t2",
                "enforce": False,  # 试运行观察模式：仅本地采集与记录 T1/T2 判定，不强制退出/不打回重开/不隔离
                "expected_response_id_prefix": "resp_0",
                "expected_response_id_length": 55,
                "min_samples_for_t2": 12,
                "shallow_avg_threshold": 60,
                "shallow_median_threshold": 25,
                "shallow_zero_ratio_threshold": 0.45,
            },
            "gemini": {
                "detector": "disabled",
                "enforce": False,
            },
            "neon": {
                "detector": "disabled",
                "enforce": False,
            },
        },
        "consecutive_alert_threshold": 3,  # 连续降智达到此次数触发本地 SMTP 邮箱告警
        "alert_cooldown_minutes": 30,  # SMTP 告警冷却分钟数，防止重复轰炸
        "smtp": {
            "enabled": False,
            "host": "",
            "port": 465,
            "security": "ssl",  # ssl | starttls | none
            "username": "",
            "password_env": "RELAY_SMTP_PASSWORD",
            "password": "",
            "from_addr": "",
            "to_addrs": [],
            "subject_prefix": "[Codex Relay 降智告警]",
        },
    },
    "docker": {
        "image": "node:22-bookworm-slim",
        "proxy": "",
        "pids_limit": 256,
    },
}


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@contextmanager
def atomic_output(path: Path) -> Iterator[Any]:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            yield handle
            handle.flush()
            os.fsync(handle.fileno())
        replace_file(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


@contextmanager
def state_transaction(state_root: Path) -> Iterator[None]:
    with file_lock(state_root / ".telemetry.lock"):
        yield


def read_meta(path: Path) -> Optional[Dict[str, Any]]:
    try:
        data = read_json_file(path)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def write_meta(path: Path, data: Dict[str, Any]) -> None:
    with atomic_output(path) as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)


def _deep_merge_settings(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    merged: Dict[str, Any] = {}
    for key, val in base.items():
        if isinstance(val, dict):
            ov = override.get(key)
            merged[key] = _deep_merge_settings(val, ov if isinstance(ov, dict) else {})
        elif key in override:
            merged[key] = override[key]
        else:
            merged[key] = list(val) if isinstance(val, list) else val
    return merged


def _apply_env_overrides(data: Dict[str, Any]) -> None:
    """Allow dynamic overrides of context window / turn limits via environment variables."""
    env = os.environ
    th = data["thresholds"]
    profiles = data.get("provider_compaction_profiles") or {}

    def _read_int(name: str) -> Optional[int]:
        raw = env.get(name)
        if raw is None or not str(raw).strip():
            return None
        try:
            return int(str(raw).strip())
        except ValueError:
            return None

    ctx_window = _read_int("RELAY_CONTEXT_WINDOW")
    hard_max_ctx = _read_int("RELAY_HARD_MAX_CONTEXT_TOKENS") or ctx_window
    steer_ctx = _read_int("RELAY_STEER_CONTEXT_TOKENS")
    hard_int_ctx = _read_int("RELAY_HARD_INTERRUPT_CONTEXT_TOKENS")
    if hard_max_ctx is not None and hard_max_ctx > 0:
        th["hard_max_context_tokens"] = hard_max_ctx
        strict_prof = profiles.get("relay_strict")
        if isinstance(strict_prof, dict):
            strict_prof["context_window"] = hard_max_ctx
    if steer_ctx is not None and steer_ctx > 0:
        th["steer_context_tokens"] = steer_ctx
        strict_prof = profiles.get("relay_strict")
        if isinstance(strict_prof, dict):
            strict_prof["steer_context_tokens"] = steer_ctx
    if hard_int_ctx is not None and hard_int_ctx > 0:
        th["hard_interrupt_context_tokens"] = hard_int_ctx
        strict_prof = profiles.get("relay_strict")
        if isinstance(strict_prof, dict):
            strict_prof["hard_interrupt_context_tokens"] = hard_int_ctx

    compat_ctx = _read_int("RELAY_COMPAT_CONTEXT_WINDOW")
    if compat_ctx is not None and compat_ctx > 0 and isinstance(profiles.get("relay_compat"), dict):
        profiles["relay_compat"]["context_window"] = compat_ctx

    oc_ctx = _read_int("RELAY_OPENCODE_CONTEXT_WINDOW")
    oc_steer = _read_int("RELAY_OPENCODE_STEER_CONTEXT_TOKENS")
    oc_hard = _read_int("RELAY_OPENCODE_HARD_INTERRUPT_CONTEXT_TOKENS")
    for pname in ("gemini", "neon"):
        prof = profiles.get(pname)
        if not isinstance(prof, dict):
            continue
        if oc_ctx is not None and oc_ctx > 0:
            prof["context_window"] = oc_ctx
        if oc_steer is not None and oc_steer > 0:
            prof["steer_context_tokens"] = oc_steer
        if oc_hard is not None and oc_hard > 0:
            prof["hard_interrupt_context_tokens"] = oc_hard

    for env_key, th_key in (
        ("RELAY_MIN_USER_TURNS", "min_user_turns"),
        ("RELAY_MIN_ASSISTANT_TURNS", "min_assistant_turns"),
        ("RELAY_STEER_HANDOFF_TURNS", "steer_handoff_turns"),
        ("RELAY_HARD_INTERRUPT_TURNS", "hard_interrupt_turns"),
        ("RELAY_HARD_MAX_TURNS", "hard_max_turns"),
    ):
        val = _read_int(env_key)
        if val is not None and val >= 1:
            th[th_key] = val

    comp_mode = str(env.get("RELAY_COMPACTION_MODE") or "").strip().lower()
    if comp_mode in ("adaptive", "force_off", "force_on"):
        data["compaction_mode"] = comp_mode


def normalize_settings(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    data = _deep_merge_settings(DEFAULT_SETTINGS, raw if isinstance(raw, dict) else {})
    if str(data.get("default_cli_mode") or "").strip().lower() not in ("codex", "opencode", "both"):
        data["default_cli_mode"] = "both"
    else:
        data["default_cli_mode"] = str(data.get("default_cli_mode")).strip().lower()
    data["custom_requirements"] = str(data.get("custom_requirements") or "").strip()
    data["setup_notes"] = str(data.get("setup_notes") or "").strip()
    if data["optimization_mode"] not in ("auto", "force_on", "off"):
        data["optimization_mode"] = "force_on"
    if data["permission_mode"] not in ("workspace_write", "full_access", "read_only"):
        data["permission_mode"] = "full_access"
    if data["execution_mode"] not in ("host_isolated", "docker_sandbox"):
        data["execution_mode"] = "host_isolated"
    if data["windows_sandbox_mode"] not in ("auto_safe", "unelevated", "inherit"):
        data["windows_sandbox_mode"] = "auto_safe"
    if data["default_clean_logs"] not in ("compact", "all", "none"):
        data["default_clean_logs"] = "compact"
    if data["min_turn_driver"] not in ("auto", "agy_guided"):
        data["min_turn_driver"] = "auto"
    if data["secret_guard_mode"] not in ("auto_replace", "block", "warn", "off"):
        data["secret_guard_mode"] = "auto_replace"
    rep = data.get("secret_guard_replacement")
    data["secret_guard_replacement"] = (
        rep.strip() if isinstance(rep, str) and rep.strip() else str(DEFAULT_SETTINGS["secret_guard_replacement"])
    )
    keywords = data.get("provider_keywords")
    if isinstance(keywords, str):
        keywords = [part.strip() for part in keywords.replace("，", ",").split(",") if part.strip()]
    if not isinstance(keywords, list):
        keywords = list(DEFAULT_SETTINGS["provider_keywords"])
    cleaned_kw: List[str] = []
    for item in keywords:
        if isinstance(item, str):
            text = item.strip()
            if text and text.lower() not in {k.lower() for k in cleaned_kw}:
                cleaned_kw.append(text)
    data["provider_keywords"] = cleaned_kw

    for bool_key in (
        "enable_websockets",
        "fast_mode",
        "sandbox_fallback_to_guarded_full_access",
        "disable_codex_auto_compact",
        "disable_guardian_and_aux_features",
        "block_auxiliary_models",
        "low_cpu_mode",
        "adaptive_resource_scaling",
        "require_git_push_before_cleanup",
        "auto_cleanup_worktree",
        "auto_cleanup_zero_change",
        "auto_cleanup_merged_to_main",
        "auto_cleanup_codex_rollouts",
        "auto_enforce_min_turns",
        "auto_handoff",
        "auto_continue_partial",
        "live_turn_guard",
    ):
        data[bool_key] = bool(data.get(bool_key))

    try:
        data["max_auto_handoffs"] = max(0, min(10, int(data.get("max_auto_handoffs", 5))))
    except (TypeError, ValueError):
        data["max_auto_handoffs"] = 5
    try:
        data["guardian_stall_max_retries"] = max(0, min(5, int(data.get("guardian_stall_max_retries", 2))))
    except (TypeError, ValueError):
        data["guardian_stall_max_retries"] = 2
    aux_models = data.get("blocked_auxiliary_models")
    if isinstance(aux_models, list):
        data["blocked_auxiliary_models"] = [str(m).strip() for m in aux_models if isinstance(m, str) and m.strip()]
    else:
        data["blocked_auxiliary_models"] = list(DEFAULT_SETTINGS["blocked_auxiliary_models"])
    try:
        data["transient_error_max_retries"] = max(0, min(5, int(data.get("transient_error_max_retries", 2))))
    except (TypeError, ValueError):
        data["transient_error_max_retries"] = 2
    try:
        data["transient_retry_backoff_sec"] = max(0, min(120, int(data.get("transient_retry_backoff_sec", 15))))
    except (TypeError, ValueError):
        data["transient_retry_backoff_sec"] = 15
    try:
        data["http_429_max_retries"] = max(0, min(5, int(data.get("http_429_max_retries", 2))))
    except (TypeError, ValueError):
        data["http_429_max_retries"] = 2
    try:
        data["http_429_backoff_sec"] = max(0, min(300, int(data.get("http_429_backoff_sec", 30))))
    except (TypeError, ValueError):
        data["http_429_backoff_sec"] = 30
    try:
        data["max_partial_followups"] = max(0, min(6, int(data.get("max_partial_followups", 2))))
    except (TypeError, ValueError):
        data["max_partial_followups"] = 2
    try:
        data["rpc_startup_timeout_sec"] = max(20, min(600, int(data.get("rpc_startup_timeout_sec", 120))))
    except (TypeError, ValueError):
        data["rpc_startup_timeout_sec"] = 120
    try:
        data["startup_concurrency_limit"] = max(1, min(32, int(data.get("startup_concurrency_limit", 8))))
    except (TypeError, ValueError):
        data["startup_concurrency_limit"] = 8
    try:
        data["codex_rollout_retention_days"] = max(1, min(90, int(data.get("codex_rollout_retention_days", 3))))
    except (TypeError, ValueError):
        data["codex_rollout_retention_days"] = 3
    try:
        data["low_cpu_thread_limit"] = max(1, min(16, int(data.get("low_cpu_thread_limit", 2))))
    except (TypeError, ValueError):
        data["low_cpu_thread_limit"] = 2
    if str(data.get("low_cpu_priority") or "").strip().lower() not in ("idle", "below_normal", "normal"):
        data["low_cpu_priority"] = "idle"
    else:
        data["low_cpu_priority"] = str(data.get("low_cpu_priority")).strip().lower()
    try:
        mem_cap = int(data.get("job_memory_limit_mb", 3072))
        data["job_memory_limit_mb"] = 0 if mem_cap <= 0 else max(512, min(32768, mem_cap))
    except (TypeError, ValueError):
        data["job_memory_limit_mb"] = 3072
    try:
        cpu_cap = int(data.get("job_cpu_rate_percent", 35))
        data["job_cpu_rate_percent"] = 0 if cpu_cap <= 0 else max(5, min(100, cpu_cap))
    except (TypeError, ValueError):
        data["job_cpu_rate_percent"] = 35
    try:
        node_cap = int(data.get("node_max_old_space_mb", 2048))
        data["node_max_old_space_mb"] = 0 if node_cap <= 0 else max(256, min(8192, node_cap))
    except (TypeError, ValueError):
        data["node_max_old_space_mb"] = 2048
    try:
        node_conc = int(data.get("node_concurrency_limit", 4))
        data["node_concurrency_limit"] = 0 if node_conc <= 0 else max(1, min(16, node_conc))
    except (TypeError, ValueError):
        data["node_concurrency_limit"] = 4
    try:
        data["adaptive_idle_threshold_sec"] = max(30, min(3600, int(data.get("adaptive_idle_threshold_sec", 180))))
    except (TypeError, ValueError):
        data["adaptive_idle_threshold_sec"] = 180
    try:
        data["moderation_stall_timeout_sec"] = max(0, min(1800, int(data.get("moderation_stall_timeout_sec", 120))))
    except (TypeError, ValueError):
        data["moderation_stall_timeout_sec"] = 120
    try:
        data["status_stale_threshold_sec"] = max(30, min(7200, int(data.get("status_stale_threshold_sec", 600))))
    except (TypeError, ValueError):
        data["status_stale_threshold_sec"] = 600

    th = data["thresholds"]
    defaults_th = DEFAULT_SETTINGS["thresholds"]
    for k, default_val in defaults_th.items():
        try:
            th[k] = max(1, int(th.get(k, default_val)))
        except (TypeError, ValueError):
            th[k] = default_val

    deg = data["degradation"]
    for bkey in ("enabled", "auto_restart_immediately", "require_min_user_turns_before_pause", "quarantine_do_not_merge"):
        deg[bkey] = bool(deg.get(bkey, True))
    if deg.get("on_degraded_action") not in ("reject_and_restart", "pause_and_review", "pause_only"):
        deg["on_degraded_action"] = "reject_and_restart"
    try:
        deg["max_review_rounds"] = max(1, min(20, int(deg.get("max_review_rounds", 8))))
    except (TypeError, ValueError):
        deg["max_review_rounds"] = 8
    try:
        deg["restart_cooldown_sec"] = max(0, min(60, int(deg.get("restart_cooldown_sec", 8))))
    except (TypeError, ValueError):
        deg["restart_cooldown_sec"] = 8
    try:
        deg["top_p_threshold"] = max(0.01, min(1.0, float(deg.get("top_p_threshold", 0.999))))
    except (TypeError, ValueError):
        deg["top_p_threshold"] = 0.999
    try:
        deg["pause_min_turns"] = max(1, min(90, int(deg.get("pause_min_turns", 40))))
    except (TypeError, ValueError):
        deg["pause_min_turns"] = 40
    try:
        deg["pause_max_turns"] = max(deg["pause_min_turns"], min(95, int(deg.get("pause_max_turns", 50))))
    except (TypeError, ValueError):
        deg["pause_max_turns"] = max(deg["pause_min_turns"], 50)
    try:
        deg["shallow_reasoning_avg_threshold"] = max(0, int(deg.get("shallow_reasoning_avg_threshold", 80)))
    except (TypeError, ValueError):
        deg["shallow_reasoning_avg_threshold"] = 80
    try:
        deg["shallow_reasoning_zero_ratio"] = max(0.0, min(1.0, float(deg.get("shallow_reasoning_zero_ratio", 0.5))))
    except (TypeError, ValueError):
        deg["shallow_reasoning_zero_ratio"] = 0.5
    try:
        deg["consecutive_alert_threshold"] = max(1, min(50, int(deg.get("consecutive_alert_threshold", 3))))
    except (TypeError, ValueError):
        deg["consecutive_alert_threshold"] = 3
    try:
        deg["alert_cooldown_minutes"] = max(0, min(1440, int(deg.get("alert_cooldown_minutes", 30))))
    except (TypeError, ValueError):
        deg["alert_cooldown_minutes"] = 30

    smtp = deg["smtp"]
    smtp["enabled"] = bool(smtp.get("enabled", False))
    if smtp.get("security") not in ("ssl", "starttls", "none"):
        smtp["security"] = "ssl"
    try:
        smtp["port"] = max(1, min(65535, int(smtp.get("port", 465))))
    except (TypeError, ValueError):
        smtp["port"] = 465
    for skey in ("host", "username", "password_env", "password", "from_addr", "subject_prefix"):
        smtp[skey] = str(smtp.get(skey) or "").strip() if skey != "password" else str(smtp.get(skey) or "")
    raw_to = smtp.get("to_addrs")
    if isinstance(raw_to, str):
        raw_to = [part.strip() for part in raw_to.replace("，", ",").replace(";", ",").split(",") if part.strip()]
    if not isinstance(raw_to, list):
        raw_to = []
    smtp["to_addrs"] = [str(x).strip() for x in raw_to if isinstance(x, str) and str(x).strip()]
    _apply_env_overrides(data)
    return data


def load_settings(state_root: Path) -> Dict[str, Any]:
    raw = read_meta(state_root / "settings.json")
    return normalize_settings(raw)


def redact_settings_for_display(settings: Dict[str, Any]) -> Dict[str, Any]:
    """Return a deep copy of settings with SMTP password redacted for tool/UI responses."""
    copied = json.loads(json.dumps(settings, ensure_ascii=False))
    smtp = ((copied.get("degradation") or {}).get("smtp")) if isinstance(copied.get("degradation"), dict) else None
    if isinstance(smtp, dict):
        raw_pw = str(smtp.get("password") or "")
        env_name = str(smtp.get("password_env") or "")
        env_present = bool(env_name and os.environ.get(env_name))
        smtp["password_configured"] = bool(raw_pw or env_present)
        smtp["password_source"] = "env" if env_present else ("config" if raw_pw else "none")
        smtp["password"] = ""
    return copied


def save_settings(state_root: Path, updates: Dict[str, Any]) -> Dict[str, Any]:
    with state_transaction(state_root):
        current = load_settings(state_root)
        # Preserve existing SMTP password when UI/caller sends empty string (unless explicitly cleared)
        sanitized_updates = json.loads(json.dumps(updates, ensure_ascii=False))
        upd_deg = sanitized_updates.get("degradation")
        if isinstance(upd_deg, dict) and isinstance(upd_deg.get("smtp"), dict):
            upd_smtp = upd_deg["smtp"]
            if upd_smtp.get("clear_password"):
                upd_smtp["password"] = ""
            elif "password" in upd_smtp and not str(upd_smtp.get("password") or ""):
                upd_smtp.pop("password", None)
            upd_smtp.pop("clear_password", None)
        merged = _deep_merge_settings(current, sanitized_updates)
        normalized = normalize_settings(merged)
        write_meta(state_root / "settings.json", normalized)
        return normalized


def normalize_usage(raw: Any) -> Dict[str, int]:
    if not isinstance(raw, dict):
        return {k: 0 for k in TOKEN_FIELDS}
    # Support both snake_case (rollout/exec) and camelCase (app-server v2).
    mapping = {
        "input_tokens": ("input_tokens", "inputTokens"),
        "cached_input_tokens": ("cached_input_tokens", "cachedInputTokens"),
        "cache_write_input_tokens": ("cache_write_input_tokens", "cacheWriteInputTokens"),
        "output_tokens": ("output_tokens", "outputTokens"),
        "reasoning_output_tokens": ("reasoning_output_tokens", "reasoningOutputTokens"),
        "total_tokens": ("total_tokens", "totalTokens"),
    }
    out: Dict[str, int] = {}
    for canonical, aliases in mapping.items():
        val = 0
        for alias in aliases:
            candidate = raw.get(alias)
            if isinstance(candidate, int) and not isinstance(candidate, bool):
                val = max(0, candidate)
                break
        out[canonical] = val
    if out["total_tokens"] == 0 and (out["input_tokens"] or out["output_tokens"]):
        out["total_tokens"] = out["input_tokens"] + out["output_tokens"]
    return out


def sum_usage(usages: List[Dict[str, Any]]) -> Dict[str, int]:
    totals = {k: 0 for k in TOKEN_FIELDS}
    for u in usages:
        norm = normalize_usage(u)
        for k in TOKEN_FIELDS:
            totals[k] += norm[k]
    return totals


def prompt_title(prompt_text: str, task_id: str = "") -> str:
    for raw_line in (prompt_text or "").splitlines():
        line = raw_line.strip().lstrip("#").strip()
        if line:
            return line[:90]
    return task_id or "未命名任务"


def load_telemetry_records(state_root: Path) -> List[Dict[str, Any]]:
    jsonl_path = state_root / "telemetry.jsonl"
    records: Dict[str, Dict[str, Any]] = {}
    if jsonl_path.is_file():
        try:
            for line in jsonl_path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict) and isinstance(rec.get("task_id"), str):
                    records[rec["task_id"]] = rec
        except OSError:
            pass
    return sorted(records.values(), key=lambda r: str(r.get("updated_at") or ""), reverse=True)


def upsert_task_record(state_root: Path, meta: Dict[str, Any]) -> None:
    task_id = meta.get("task_id")
    if not isinstance(task_id, str) or not task_id:
        return
    relay_metrics = ((meta.get("relay_state") or {}).get("metrics")) or {}
    deg = meta.get("degradation") or {}
    compact_record = {
        "task_id": task_id,
        "chain_id": meta.get("chain_id"),
        "chain_segment": meta.get("chain_segment", 1),
        "parent_task_id": meta.get("parent_task_id"),
        "title": meta.get("title") or task_id,
        "status": meta.get("status"),
        "relay_active": bool((meta.get("relay_state") or {}).get("active")),
        "matched_keyword": (meta.get("relay_state") or {}).get("matched_keyword"),
        "effective_model": meta.get("effective_model"),
        "effective_reasoning_effort": meta.get("effective_reasoning_effort"),
        "round": meta.get("round", 1),
        "user_turns": relay_metrics.get("user_turns", 0),
        "assistant_turns": relay_metrics.get("assistant_turns", 0),
        "peak_context_tokens": relay_metrics.get("context_input_tokens", 0),
        "cache_hit_ratio": relay_metrics.get("cache_hit_ratio"),
        "min_top_p": deg.get("min_top_p"),
        "degraded": bool(deg.get("degraded")),
        "quarantined": bool(deg.get("quarantined")),
        "total_duration_seconds": meta.get("total_duration_seconds", meta.get("duration_seconds", 0.0)),
        "total_tokens": normalize_usage(meta.get("total_usage") or meta.get("usage")).get("total_tokens", 0),
        "worktree_cleaned": bool((meta.get("worktree") or {}).get("cleaned_at")),
        "feedback": meta.get("feedback") or {},
        "created_at": meta.get("created_at"),
        "updated_at": meta.get("updated_at") or utc_now(),
    }
    with state_transaction(state_root):
        existing = {r["task_id"]: r for r in load_telemetry_records(state_root)}
        existing[task_id] = compact_record
        ordered = sorted(existing.values(), key=lambda r: str(r.get("updated_at") or ""), reverse=True)
        with atomic_output(state_root / "telemetry.jsonl") as out:
            for item in ordered:
                out.write(json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n")
        _write_csv_and_report(state_root, ordered)


def _write_csv_and_report(state_root: Path, records: List[Dict[str, Any]]) -> None:
    fields = [
        "task_id",
        "chain_id",
        "chain_segment",
        "status",
        "relay_active",
        "matched_keyword",
        "effective_model",
        "effective_reasoning_effort",
        "user_turns",
        "assistant_turns",
        "peak_context_tokens",
        "total_duration_seconds",
        "total_tokens",
        "worktree_cleaned",
        "updated_at",
    ]
    with atomic_output(state_root / "telemetry.csv") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in records:
            writer.writerow(row)

    lines = [
        "# Codex Relay Castor 任务遥测汇总",
        "",
        f"更新时间：{utc_now()} | 累计任务数：{len(records)}",
        "",
        "| 任务 ID | 状态 | 模式 | 模型 | 用户轮 | 助手轮 | 上下文峰值 | 耗时(s) | 清理状态 |",
        "| :--- | :--- | :--- | :--- | ---: | ---: | ---: | ---: | :--- |",
    ]
    for r in records[:50]:
        mode = f"Relay({r.get('matched_keyword') or 'on'})" if r.get("relay_active") else "原生透传"
        ctx = f"{int(r.get('peak_context_tokens') or 0) // 1000}K"
        cleaned = "已清理" if r.get("worktree_cleaned") else "活跃/保留"
        lines.append(
            f"| `{r['task_id']}` | {r.get('status')} | {mode} | `{r.get('effective_model') or '-'}` | "
            f"{r.get('user_turns', 0)} | {r.get('assistant_turns', 0)} | {ctx} | "
            f"{r.get('total_duration_seconds', 0)} | {cleaned} |"
        )
    with atomic_output(state_root / "report.md") as handle:
        handle.write("\n".join(lines) + "\n")


def record_feedback(state_root: Path, task_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    task_dir = state_root / "tasks" / task_id
    meta_path = task_dir / "meta.json"
    with state_transaction(state_root):
        meta = read_meta(meta_path)
        if not meta:
            raise ValueError(f"未找到任务：{task_id}")
        fb = dict(meta.get("feedback") or {})
        for key in ("rating", "verdict", "tags", "notes"):
            if key in payload and payload[key] is not None:
                fb[key] = payload[key]
        if payload.get("user_first_prompt"):
            prompts = list(fb.get("user_first_prompts") or [])
            prompts.append(
                {
                    "round": payload.get("round") or meta.get("round", 1),
                    "prompt": str(payload["user_first_prompt"])[:2000],
                    "at": utc_now(),
                }
            )
            fb["user_first_prompts"] = prompts[-20:]
        fb["updated_at"] = utc_now()
        meta["feedback"] = fb
        meta["updated_at"] = utc_now()
        write_meta(meta_path, meta)
    upsert_task_record(state_root, meta)
    return {"task_id": task_id, "feedback": fb}


def record_conversation_id(state_root: Path, task_id: str, conversation_id: str) -> bool:
    meta_path = state_root / "tasks" / task_id / "meta.json"
    if not meta_path.is_file():
        return False
    with state_transaction(state_root):
        meta = read_meta(meta_path)
        if not meta or meta.get("conversation_id"):
            return False
        meta["conversation_id"] = conversation_id
        write_meta(meta_path, meta)
    return True
