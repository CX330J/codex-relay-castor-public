"""Safety & quality guards for Codex Relay Castor:
- Secret / credential false-positive preflight guard (prevents upstream credential false-positive blocks)
- Multi-agent duplicate dispatch detector
- Repository copyleft (GPL/AGPL/LGPL) and sensitive-file hygiene check
- HANDOFF.md reader, desensitizer, and fallback synthesizer
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_SAMPLE_REPLACEMENT = "cfg_val"

SAFE_PLACEHOLDER_WORDS = (
    "cfg_val",
    "local_val",
    "local_sample_value",
    "example",
    "placeholder",
    "dummy",
    "sample",
    "mock",
    "fake",
    "redacted",
    "your_",
    "your-",
    "<token",
    "<api",
    "<key",
    "<secret",
    "***",
    "xxx",
    "changeme",
    "test-token",
    "test_token",
)

# Patterns aligned with strict upstream credential detectors (including unit-test false positives).
SECRET_PATTERNS: List[Tuple[str, re.Pattern[str]]] = [
    ("pem_private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("openai_or_sk_key", re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}\b")),
    ("github_pat", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{10,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{10,}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_\-]{10,}\b")),
    ("jwt_like", re.compile(r"\beyJ[A-Za-z0-9_\-]{6,}\.eyJ[A-Za-z0-9_\-]{6,}\.[A-Za-z0-9_\-]{6,}\b")),
    (
        "authorization_bearer",
        re.compile(
            r"(?i)\b(?:Proxy-)?Authorization\\?['\"]?\s*[:=,]\s*\\?['\"]?(?:(?:Bearer|Basic|Token|Digest)\s+)?([A-Za-z0-9._\-+/=]{4,})\\?['\"]?"
        ),
    ),
    (
        "token_field_value",
        re.compile(
            r"(?i)\b(?:access_token|refresh_token|id_token|auth_token|oauth_token|bearer_token|"
            r"session_token|csrf_token|bot_token|token|api_key|apikey|access_key|private_key|"
            r"signing_key|master_key|secret_key|auth_key|client_secret|api_secret|app_secret|"
            r"webhook_secret|signing_secret|jwt_secret|secret|password|passwd|pwd|passphrase|"
            r"credential|x-api-key|x-auth-token|x-access-token|x-csrf-token|x-session-token|"
            r"set-cookie|cookie)"
            r"\s*[:=]\s*['\"]?([A-Za-z0-9._\-+/=]{6,})['\"]?"
        ),
    ),
]


def _is_obvious_placeholder(value: str) -> bool:
    low = value.lower().strip()
    if not low:
        return True
    if any(word in low for word in SAFE_PLACEHOLDER_WORDS):
        return True
    # Repeated single char like "aaaaaaaaaaaaaaaa" or "0000000000000000"
    if len(set(low)) <= 3:
        return True
    return False


def scan_secret_risks(text: str) -> List[Dict[str, Any]]:
    """Scan prompt/handoff text for credential-like patterns that could trigger upstream credential blocks."""
    if not text:
        return []
    findings: List[Dict[str, Any]] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        for rule_name, pattern in SECRET_PATTERNS:
            for match in pattern.finditer(line):
                captured = match.group(1) if match.lastindex else match.group(0)
                if _is_obvious_placeholder(captured):
                    continue
                preview = match.group(0)
                masked = preview[:10] + "…" + preview[-4:] if len(preview) > 18 else "[已脱敏]"
                findings.append(
                    {
                        "rule": rule_name,
                        "line": line_no,
                        "masked_match": masked,
                        "suggestion": "请改为简短普通词（如 cfg_val / local_val）或拆分字符串拼接，避免触发上游凭据误判。",
                    }
                )
    return findings


def sanitize_secret_text(text: str, placeholder: str = DEFAULT_SAMPLE_REPLACEMENT) -> Tuple[str, int]:
    """Auto-replace any credential-like tokens or risky prefixes with neutral local sample words."""
    if not text:
        return "", 0
    redactions = 0
    sanitized = text

    def _replace(match: re.Match[str]) -> str:
        nonlocal redactions
        captured = match.group(1) if match.lastindex else match.group(0)
        if _is_obvious_placeholder(captured):
            return match.group(0)
        redactions += 1
        if match.lastindex:
            return match.group(0).replace(captured, placeholder)
        return placeholder

    for _, pattern in SECRET_PATTERNS:
        sanitized = pattern.sub(_replace, sanitized)
    return sanitized, redactions


def sanitize_handoff_text(text: str, placeholder: str = DEFAULT_SAMPLE_REPLACEMENT) -> Tuple[str, int]:
    """Desensitize any credential-like fragments in HANDOFF.md text before reusing across sessions."""
    return sanitize_secret_text(text, placeholder=placeholder)


def normalize_prompt_tokens(text: str) -> set[str]:
    low = (text or "").lower()
    tokens: set[str] = set()
    # ASCII/alphanumeric words
    for word in re.findall(r"[a-z0-9_]{2,}", low):
        tokens.add(word)
    # CJK bigrams so Chinese prompts without spaces tokenize accurately
    for seg in re.findall(r"[\u4e00-\u9fff]{2,}", low):
        for i in range(len(seg) - 1):
            tokens.add(seg[i : i + 2])
    return tokens


def prompt_fingerprint(text: str) -> str:
    norm = " ".join(sorted(normalize_prompt_tokens(text)))
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def check_duplicate_dispatch(
    spec_text: str,
    workdir: Path,
    recent_tasks: List[Dict[str, Any]],
    *,
    similarity_threshold: float = 0.85,
) -> Optional[Dict[str, Any]]:
    """Warn if a nearly identical prompt is dispatched to the same workspace (Multi-agent deduplication rule)."""
    target_tokens = normalize_prompt_tokens(spec_text)
    if len(target_tokens) < 6:
        return None
    target_fp = prompt_fingerprint(spec_text)
    target_dir = str(workdir.resolve()).lower()

    for task in recent_tasks:
        if task.get("status") not in ("starting", "running", "completed"):
            continue
        other_dir = str(task.get("requested_workdir") or task.get("effective_workdir") or "").lower()
        if other_dir != target_dir:
            continue
        other_fp = task.get("spec_fingerprint")
        if other_fp and other_fp == target_fp:
            return {
                "duplicate_of": task.get("task_id"),
                "similarity": 1.0,
                "message": (
                    f"检测到与近期任务 `{task.get('task_id')}` 高度相同的派发提示词。"
                    "编排规则提示：多 Agent 并行请拆分为互不重叠的子任务，重复任务不计入通过奖励。"
                ),
            }
        other_tokens = set(task.get("spec_tokens_sample") or [])
        if other_tokens:
            inter = len(target_tokens & other_tokens)
            union = len(target_tokens | other_tokens)
            sim = inter / max(1, union)
            if sim >= similarity_threshold:
                return {
                    "duplicate_of": task.get("task_id"),
                    "similarity": round(sim, 2),
                    "message": (
                        f"检测到与任务 `{task.get('task_id')}` 的提示词相似度达 {int(sim * 100)}%。"
                        "建议确认职责互不重叠，避免命中 多 Agent 重复派发规则。"
                    ),
                }
    return None


def inspect_repo_hygiene(workdir: Path) -> List[str]:
    """Non-blocking hygiene warnings for copyleft licenses and unignored sensitive files."""
    warnings: List[str] = []
    if not workdir.is_dir():
        return warnings

    for name in ("LICENSE", "LICENSE.md", "LICENSE.txt", "COPYING"):
        lic = workdir / name
        if lic.is_file():
            try:
                head = lic.read_text(encoding="utf-8", errors="replace")[:2500]
            except OSError:
                continue
            if re.search(r"\b(?:GNU\s+(?:GENERAL|LESSER|AFFERO)\s+PUBLIC\s+LICENSE|AGPL|LGPL|GPLv?[23])\b", head, re.I):
                warnings.append(
                    f"检测到 `{name}` 包含 GPL/AGPL/LGPL 开源协议：部分托管/中继环境会限制或过滤 GPL/AGPL/LGPL 仓库会话。"
                )
            break

    sensitive_hits: List[str] = []
    for candidate in (".env", ".env.local", ".env.production", "id_rsa", "id_ed25519", "auth.json"):
        if (workdir / candidate).is_file():
            sensitive_hits.append(candidate)
    for pattern in ("*.pem", "*.key"):
        for found in list(workdir.glob(pattern))[:3]:
            sensitive_hits.append(found.name)
    if sensitive_hits:
        warnings.append(
            f"工作区根目录存在敏感文件 {', '.join(sorted(set(sensitive_hits)))}：严禁让 Codex 读取或打印其内容，以免触发 上游凭据安全扫描拦截。"
        )
    return warnings


def read_or_synthesize_handoff(
    *,
    workdir: Path,
    task_id: str,
    objective: str,
    report: Any,
    git_summary: Dict[str, Any],
    reason: str,
    write_if_missing: bool = True,
) -> Dict[str, Any]:
    """Read existing HANDOFF.md (desensitized) or synthesize a clean 5-section fallback HANDOFF.md."""
    handoff_path = workdir / "HANDOFF.md"
    synthesized = False

    if handoff_path.is_file():
        raw_text = handoff_path.read_text(encoding="utf-8", errors="replace").strip()
    else:
        raw_text = ""

    if raw_text:
        clean_text, redactions = sanitize_handoff_text(raw_text)
        if redactions > 0:
            try:
                handoff_path.write_text(clean_text, encoding="utf-8")
            except OSError:
                pass
    else:
        synthesized = True
        rep = report if isinstance(report, dict) else {}
        files_changed = rep.get("files_changed") if isinstance(rep.get("files_changed"), list) else []
        commands_run = rep.get("commands_run") if isinstance(rep.get("commands_run"), list) else []
        open_issues = rep.get("open_issues") if isinstance(rep.get("open_issues"), list) else []
        next_steps = rep.get("next_steps") if isinstance(rep.get("next_steps"), list) else []
        summary = str(rep.get("summary") or "上一会话已接近安全交接点，需要新会话接续完成剩余工作。")
        tests_summary = str(rep.get("tests_summary") or "请先复核当前测试状态")
        diff_stat = str(git_summary.get("diff_stat") or "").strip()
        status_short = str(git_summary.get("status_short") or "").strip()

        lines = [
            "# 任务交接单（HANDOFF）",
            "",
            f"- 来源任务：`{task_id}`",
            f"- 交接原因：{reason}",
            "",
            "## 1. 当前总目标与验收标准",
            objective.strip()[:1200] or "继续完成上一会话未结束的开发与验证目标。",
            "",
            "## 2. 已完成改动清单",
            summary,
        ]
        if files_changed:
            lines.append("")
            lines.extend(f"- `{f}`" for f in files_changed[:40])
        if diff_stat:
            lines.extend(["", "```text", diff_stat[:2000], "```"])
        if status_short:
            lines.extend(["", "当前 `git status --short`：", "```text", status_short[:1200], "```"])

        lines.extend(["", "## 3. 已运行验证与真实结果", tests_summary])
        if commands_run:
            lines.extend(f"- {c}" for c in commands_run[:15])

        lines.extend(["", "## 4. 未完成事项与下一步第一条指令"])
        if next_steps:
            lines.extend(f"- {s}" for s in next_steps[:10])
        elif open_issues:
            lines.extend(f"- {i}" for i in open_issues[:10])
        else:
            lines.append("- 检查当前分支已有改动，补齐剩余功能与测试并执行完整回归验证。")
        lines.append("- 新会话开场白：请先阅读项目根目录 HANDOFF.md 与 git status --short，本轮完成上述第 1 项子任务并以对应针对性测试通过为验收标准。")

        lines.extend(
            [
                "",
                "## 5. 关键约束与已排雷结论",
                "- 严禁在代码、测试样例、日志或本文件中写入真实密钥、敏感词过滤正则或类真实 Token 格式（一律用简短词 `cfg_val` / `local_val` 或拼接）。",
                "- 严禁执行上下文压缩（`/compact`）或中途切换非目标模型；结束前确保工具调用均已配对返回且用完整简洁语句收尾。",
                "- 接近本地 80% 安全冗余交接预警水位（当前默认 104 轮 / 112 次调用 / 320K 输入；官方 85% 为 111/119/340K，GPT 硬上限 130 轮 / 140 次 / 400K，Gemini 800K/1M）或收到 `X-Pirten-Handoff-Status: warn/rotate_required` 时请再次收尾更新本文件。",
            ]
        )
        clean_text, redactions = sanitize_handoff_text("\n".join(lines) + "\n")
        if write_if_missing and workdir.is_dir():
            try:
                handoff_path.write_text(clean_text, encoding="utf-8")
            except OSError:
                pass

    return {
        "file": str(handoff_path),
        "relative_file": "HANDOFF.md",
        "synthesized": synthesized,
        "redactions": redactions,
        "summary_excerpt": clean_text[:2500],
    }
