"""Consecutive degradation streak tracker and zero-dependency local SMTP email alert sender."""

from __future__ import annotations

import datetime
import os
import smtplib
import ssl
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from telemetry import read_meta, state_transaction, utc_now, write_meta

DEGRADATION_STATE_FILE = "degradation_state.json"


def _default_state() -> Dict[str, Any]:
    return {
        "consecutive_degraded_count": 0,
        "total_degraded_count": 0,
        "total_healthy_count": 0,
        "last_degraded_at": None,
        "last_healthy_at": None,
        "last_alert_at": None,
        "last_alert_error": None,
        "recent_degraded_events": [],
        "updated_at": utc_now(),
    }


def load_degradation_state(state_root: Path) -> Dict[str, Any]:
    raw = read_meta(state_root / DEGRADATION_STATE_FILE)
    if not isinstance(raw, dict):
        return _default_state()
    base = _default_state()
    base.update(raw)
    if not isinstance(base.get("recent_degraded_events"), list):
        base["recent_degraded_events"] = []
    return base


def _resolve_smtp_password(smtp_cfg: Dict[str, Any]) -> str:
    env_name = str(smtp_cfg.get("password_env") or "").strip()
    if env_name:
        env_val = os.environ.get(env_name)
        if env_val:
            return env_val
    return str(smtp_cfg.get("password") or "")


def _parse_utc(ts: Optional[str]) -> Optional[datetime.datetime]:
    if not ts:
        return None
    try:
        return datetime.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        return None


def send_smtp_email(
    *,
    smtp_cfg: Dict[str, Any],
    subject: str,
    body_text: str,
    timeout: float = 15.0,
    smtp_factory: Optional[Callable[..., Any]] = None,
) -> Tuple[bool, str]:
    """Send a plain-text UTF-8 alert email using Python stdlib smtplib (SSL / STARTTLS / NONE)."""
    host = str(smtp_cfg.get("host") or "").strip()
    port = int(smtp_cfg.get("port") or 465)
    security = str(smtp_cfg.get("security") or "ssl").strip().lower()
    username = str(smtp_cfg.get("username") or "").strip()
    password = _resolve_smtp_password(smtp_cfg)
    from_addr = str(smtp_cfg.get("from_addr") or username).strip()
    to_addrs = [str(x).strip() for x in (smtp_cfg.get("to_addrs") or []) if isinstance(x, str) and str(x).strip()]

    if not host:
        return False, "未配置 SMTP 服务器地址 (smtp.host)"
    if not from_addr:
        return False, "未配置发件人地址 (smtp.from_addr 或 smtp.username)"
    if not to_addrs:
        return False, "未配置收件人列表 (smtp.to_addrs)"

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = ", ".join(to_addrs)
    msg.set_content(body_text, subtype="plain", charset="utf-8")

    try:
        if smtp_factory is not None:
            client = smtp_factory(host=host, port=port, security=security, timeout=timeout)
        elif security == "ssl":
            ctx = ssl.create_default_context()
            client = smtplib.SMTP_SSL(host=host, port=port, timeout=timeout, context=ctx)
        else:
            client = smtplib.SMTP(host=host, port=port, timeout=timeout)

        with client:
            if security == "starttls" and smtp_factory is None:
                client.ehlo()
                client.starttls(context=ssl.create_default_context())
                client.ehlo()
            if username and password:
                client.login(username, password)
            client.send_message(msg)
        return True, f"告警邮件已发送至 {', '.join(to_addrs)}"
    except Exception as exc:
        return False, f"SMTP 发送失败：{exc}"


def send_test_smtp_email(
    *,
    settings: Dict[str, Any],
    smtp_factory: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    deg_cfg = settings.get("degradation") or {}
    smtp_cfg = deg_cfg.get("smtp") or {}
    prefix = str(smtp_cfg.get("subject_prefix") or "[Codex Relay 降智告警]").strip()
    ok, detail = send_smtp_email(
        smtp_cfg=smtp_cfg,
        subject=f"{prefix} 本地 SMTP 连通性测试",
        body_text=(
            "这是一封来自 Codex Relay Castor 的本地 SMTP 测试邮件。\n\n"
            f"测试时间：{utc_now()}\n"
            f"连续降智触发阈值：{deg_cfg.get('consecutive_alert_threshold', 3)} 次\n"
            f"冷却间隔：{deg_cfg.get('alert_cooldown_minutes', 30)} 分钟\n\n"
            "收到本邮件表示您的降智告警通道配置正常。"
        ),
        smtp_factory=smtp_factory,
    )
    return {"ok": ok, "message": detail}


def record_task_degradation_outcome(
    *,
    state_root: Path,
    settings: Dict[str, Any],
    task_id: str,
    model: Optional[str],
    provider_name: Optional[str],
    degraded: bool,
    observed: bool,
    min_top_p: Optional[float],
    avg_reasoning_tokens: Optional[float],
    worktree_branch: Optional[str],
    smtp_factory: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Update persistent consecutive degradation counter and fire local SMTP alert on streak threshold."""
    deg_cfg = settings.get("degradation") or {}
    threshold = max(1, int(deg_cfg.get("consecutive_alert_threshold", 3)))
    cooldown_min = max(0, int(deg_cfg.get("alert_cooldown_minutes", 30)))
    smtp_cfg = deg_cfg.get("smtp") or {}

    alert_attempted = False
    alert_sent = False
    alert_message: Optional[str] = None
    now_iso = utc_now()

    with state_transaction(state_root):
        st = load_degradation_state(state_root)
        if degraded:
            st["consecutive_degraded_count"] = int(st.get("consecutive_degraded_count") or 0) + 1
            st["total_degraded_count"] = int(st.get("total_degraded_count") or 0) + 1
            st["last_degraded_at"] = now_iso
            events: List[Dict[str, Any]] = list(st.get("recent_degraded_events") or [])
            events.append(
                {
                    "ts": now_iso,
                    "task_id": task_id,
                    "model": model,
                    "provider": provider_name,
                    "min_top_p": min_top_p,
                    "avg_reasoning_tokens": avg_reasoning_tokens,
                    "worktree_branch": worktree_branch,
                }
            )
            st["recent_degraded_events"] = events[-20:]
        elif observed:
            st["consecutive_degraded_count"] = 0
            st["total_healthy_count"] = int(st.get("total_healthy_count") or 0) + 1
            st["last_healthy_at"] = now_iso

        st["updated_at"] = now_iso

        streak = int(st.get("consecutive_degraded_count") or 0)
        cooldown_ok = True
        last_alert_dt = _parse_utc(st.get("last_alert_at"))
        if last_alert_dt is not None and cooldown_min > 0:
            elapsed = (datetime.datetime.now(datetime.timezone.utc) - last_alert_dt).total_seconds()
            if elapsed < cooldown_min * 60:
                cooldown_ok = False

        should_alert = bool(degraded and streak >= threshold and smtp_cfg.get("enabled") and cooldown_ok)
        if should_alert:
            alert_attempted = True
            prefix = str(smtp_cfg.get("subject_prefix") or "[Codex Relay 降智告警]").strip()
            recent_lines = []
            for ev in (st.get("recent_degraded_events") or [])[-streak:]:
                recent_lines.append(
                    f"- [{ev.get('ts')}] task={ev.get('task_id')} | model={ev.get('model') or '-'} | "
                    f"min_top_p={ev.get('min_top_p')} | avg_reasoning={ev.get('avg_reasoning_tokens')} | "
                    f"branch={ev.get('worktree_branch') or '-'}"
                )
            body = (
                f"检测到连续 {streak} 次任务命中疑似降智（阈值：{threshold} 次），相关会话均已触发 21~30 轮止损暂停并隔离，严禁直接合入主线。\n\n"
                f"当前触发任务：{task_id}\n"
                f"供应商 / 模型：{provider_name or '-'} / {model or '-'}\n"
                f"最低 top_p：{min_top_p}\n"
                f"平均思考 Tokens：{avg_reasoning_tokens}\n"
                f"隔离分支：{worktree_branch or '无'}\n\n"
                "最近连续降智记录：\n"
                + ("\n".join(recent_lines) if recent_lines else "（无）")
                + "\n\n建议处理：\n"
                "1. 暂停大并发任务，检查中转/上游线路状态；\n"
                "2. 对隔离分支使用新会话独立校验或派发二轮满血审核，确认 top_p=1.0 通过后再决定是否合入主线。\n"
            )
            ok, msg = send_smtp_email(
                smtp_cfg=smtp_cfg,
                subject=f"{prefix} 连续 {streak} 次命中疑似降智 (top_p={min_top_p})",
                body_text=body,
                smtp_factory=smtp_factory,
            )
            alert_sent = ok
            alert_message = msg
            if ok:
                st["last_alert_at"] = now_iso
                st["last_alert_error"] = None
            else:
                st["last_alert_error"] = msg

        write_meta(state_root / DEGRADATION_STATE_FILE, st)

    return {
        "consecutive_degraded_count": st["consecutive_degraded_count"],
        "total_degraded_count": st["total_degraded_count"],
        "total_healthy_count": st["total_healthy_count"],
        "alert_threshold": threshold,
        "alert_attempted": alert_attempted,
        "alert_sent": alert_sent,
        "alert_message": alert_message,
        "last_alert_at": st.get("last_alert_at"),
    }
