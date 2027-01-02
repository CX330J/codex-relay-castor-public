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
    if is_safe_env_expr(value):
        return True
    # Repeated single char like "aaaaaaaaaaaaaaaa" or "0000000000000000"
    if len(set(low)) <= 3:
        return True
    return False


MAX_HANDOFF_BYTES = 262144  # 256 KiB cap for safe HANDOFF.md reading
HISTORY_REF_REMOVED = "[已移除历史引用]"
NOTICE_REDACTED = "[NOTICE_REDACTED]"

_HISTORY_REF_RE = re.compile(r"\bpirten_ref:v[0-9A-Za-z._:\-]{2,}\b")
_SPDX_OR_COPYRIGHT_RE = re.compile(
    r"(?im)^[ \t]*(?://|#|/\*|\*|--)?[ \t]*"
    r"(?:SPDX-License-Identifier\s*:[^\r\n]+|Copyright\s+(?:\(c\)|©|\d{4})[^\r\n]{4,180})"
)

_ENV_KEY_ARG_RE = r"""\s*(?:\\?["'])[A-Za-z0-9_.:-]+(?:\\?["'])\s*"""
_EMPTY_DEFAULT_ARG_RE = r"""(?:,\s*(?:\\?["']\\?["']|None|null|undefined|nil))?"""
_SAFE_ENV_ATOM_RE = re.compile(
    r"^(?:"
    r"(?:process|Deno|Bun)\.env(?:\?\.)?(?:\.[A-Za-z_]\w*|\[" + _ENV_KEY_ARG_RE + r"\]|\.get\(" + _ENV_KEY_ARG_RE + _EMPTY_DEFAULT_ARG_RE + r"\))"
    r"|import\.meta\.env(?:\?\.)?(?:\.[A-Za-z_]\w*|\[" + _ENV_KEY_ARG_RE + r"\])"
    r"|os\.environ(?:\[" + _ENV_KEY_ARG_RE + r"\]|\.get\(" + _ENV_KEY_ARG_RE + _EMPTY_DEFAULT_ARG_RE + r"\))"
    r"|(?:os\.(?:getenv|Getenv|LookupEnv)|System\.(?:getenv|getProperty)|getenv)\(" + _ENV_KEY_ARG_RE + _EMPTY_DEFAULT_ARG_RE + r"\)"
    r"|(?:std::)?env::var\(" + _ENV_KEY_ARG_RE + r"\)"
    r"|ENV(?:\[" + _ENV_KEY_ARG_RE + r"\]|\.fetch\(" + _ENV_KEY_ARG_RE + _EMPTY_DEFAULT_ARG_RE + r"\))"
    r"|\$env:[A-Za-z_][A-Za-z0-9_]*"
    r"|BuildConfig\.[A-Z_][A-Z0-9_]*"
    r")(?:[!?]{1,2})?(?:\.(?:trim|strip|toString|unwrap|orEmpty)\(\))?[,;]?$",
    re.IGNORECASE,
)
_FALLBACK_KEY_RE = re.compile(
    r"(?i)((?:secret|passphrase|passwd|password|pwd|token|api[_-]?key|private[_-]?key|"
    r"client[_-]?secret|access[_-]?key(?:[_-]?(?:id|secret))?|authorization|cookie|"
    r"x-api-key|x-auth-token|密钥|密码|口令)\s*[:=：]\s*)"
)
_QUOTED_FALLBACK_RE = re.compile(
    r"(\s*(?:\?:|\?\?|\|\||\bor\b)\s*)([\"'])([^\"'\r\n]+)\2",
    re.IGNORECASE,
)


def is_safe_env_expr(value: str) -> bool:
    """Return True if value is a safe env/config lookup expression (no hardcoded literal)."""
    stripped = (value or "").strip()
    if not stripped or stripped[0] in ("'", '"'):
        return False
    return bool(_SAFE_ENV_ATOM_RE.match(stripped))


def mask_env_fallback_literals(text: str, placeholder: str = DEFAULT_SAMPLE_REPLACEMENT) -> Tuple[str, int]:
    """Keep safe env-var lookups intact while masking hardcoded fallback literals after `??`/`||`/`or`/`?:`."""
    if not text or not any(op in text for op in ("?:", "??", "||", " or ")):
        return text or "", 0
    count = 0

    def _replace_fallback(line: str) -> str:
        nonlocal count
        key_match = _FALLBACK_KEY_RE.search(line)
        if not key_match:
            return line
        tail = line[key_match.end():]
        # Only preserve if the RHS actually begins with a safe env lookup
        head_atom = re.split(r"\s*(?:\?:|\?\?|\|\||\bor\b)\s*", tail, maxsplit=1)[0].strip()
        if not is_safe_env_expr(head_atom):
            return line

        def _sub(m: re.Match[str]) -> str:
            nonlocal count
            lit = m.group(3)
            if _is_obvious_placeholder(lit):
                return m.group(0)
            count += 1
            return f"{m.group(1)}{m.group(2)}{placeholder}{m.group(2)}"

        return line[: key_match.end()] + _QUOTED_FALLBACK_RE.sub(_sub, tail)

    new_lines = [_replace_fallback(ln) for ln in text.splitlines(keepends=True)]
    return "".join(new_lines), count


def strip_history_refs_and_notices(text: str) -> Tuple[str, int]:
    """Strip copied `pirten_ref:v...` history pointers and SPDX/Copyright boilerplate lines."""
    if not text:
        return "", 0
    total = 0
    out, n1 = _HISTORY_REF_RE.subn(HISTORY_REF_REMOVED, text)
    total += n1
    out, n2 = _SPDX_OR_COPYRIGHT_RE.subn(NOTICE_REDACTED, out)
    total += n2
    return out, total


def safe_read_handoff_digest(path: Path, max_bytes: int = MAX_HANDOFF_BYTES) -> Optional[Dict[str, Any]]:
    """Safely read a regular, non-symlink HANDOFF file (<= max_bytes) and return text + SHA-256."""
    import stat as _stat

    p = Path(path)
    try:
        st = p.lstat()
    except OSError:
        return None
    if _stat.S_ISLNK(st.st_mode) or not _stat.S_ISREG(st.st_mode):
        return None
    if st.st_size <= 0 or st.st_size > max_bytes:
        return None
    try:
        raw_bytes = p.read_bytes()
    except OSError:
        return None
    if len(raw_bytes) > max_bytes:
        return None
    text = raw_bytes.decode("utf-8", errors="replace").strip()
    if not text:
        return None
    return {
        "text": text,
        "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "size_bytes": len(raw_bytes),
    }


def strip_cross_model_encrypted_items(
    items: List[Any],
    *,
    target_family: Optional[str] = None,
    item_owners: Optional[Dict[str, str]] = None,
) -> Tuple[List[Any], int]:
    """Pure, non-mutating filter that drops foreign `reasoning.encrypted_content` items.

    Prevents upstream HTTP 400 errors when switching between official and custom models
    inside the same thread history.
    """
    if not items:
        return [], 0
    owners = item_owners or {}
    norm_target = (target_family or "").strip().lower()
    kept: List[Any] = []
    dropped = 0
    for item in items:
        if isinstance(item, dict) and item.get("type") == "reasoning" and item.get("encrypted_content"):
            item_id = str(item.get("id") or "")
            owner = str(owners.get(item_id) or item.get("model_family") or "").strip().lower()
            if not norm_target or (owner and owner != norm_target):
                dropped += 1
                continue
        kept.append(item)
    return kept, dropped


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
                if match.lastindex and rule_name == "token_field_value":
                    rhs_full = line[match.start(1):].strip()
                    head_atom = re.split(r"\s*(?:\?:|\?\?|\|\||\bor\b)\s*", rhs_full, maxsplit=1)[0].strip()
                    if is_safe_env_expr(head_atom):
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
    handoff_sha256: Optional[str] = None

    digest_info = safe_read_handoff_digest(handoff_path)
    if digest_info is not None:
        raw_text = str(digest_info["text"])
        handoff_sha256 = str(digest_info["sha256"])
    else:
        raw_text = ""

    if raw_text:
        clean_text, redactions = sanitize_handoff_text(raw_text)
        clean_text, extra_red = strip_history_refs_and_notices(clean_text)
        redactions += extra_red
        if redactions > 0:
            handoff_sha256 = hashlib.sha256(clean_text.encode("utf-8")).hexdigest()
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
                "- 接近本地 80% 安全冗余交接预警水位（当前默认 80 轮 / 80 次调用 / 200K 输入；官方 85% 为 85/85/212.5K，GPT 硬上限 100 轮 / 100 次 / 250K，Gemini 140 轮 / 140 次 / 850K/1M）或收到 `X-Pirten-Handoff-Status: warn/rotate_required` 时请再次收尾更新本文件。",
            ]
        )
        clean_text, redactions = sanitize_handoff_text("\n".join(lines) + "\n")
        if write_if_missing and workdir.is_dir():
            try:
                handoff_path.write_text(clean_text, encoding="utf-8")
            except OSError:
                pass

    if handoff_sha256 is None and clean_text:
        handoff_sha256 = hashlib.sha256(clean_text.encode("utf-8")).hexdigest()

    return {
        "file": str(handoff_path),
        "relative_file": "HANDOFF.md",
        "synthesized": synthesized,
        "redactions": redactions,
        "sha256": handoff_sha256,
        "summary_excerpt": clean_text[:2500],
    }
