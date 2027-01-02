#!/usr/bin/env python3
"""Synchronize human-readable prompt/rule/doc files from `rules/cloud_rules.json`.

Single Source of Truth: `rules/cloud_rules.json`
Whenever official turn/call/context limits or golden-zone policies change (e.g. via Muse
monitoring the official group), running this script deterministically updates every
allowlisted prompt, rule, template, schema, manifest, and installer default file so
text instructions stay 100% consistent with live runtime thresholds.

Usage:
    python scripts/sync_rule_docs.py               # sync in-place
    python scripts/sync_rule_docs.py --check       # exit 1 if any file is out of sync
    python scripts/sync_rule_docs.py --json        # print structured JSON summary
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

ROOT = Path(__file__).resolve().parent.parent
MCP_DIR = ROOT / "mcp"
if str(MCP_DIR) not in sys.path:
    sys.path.insert(0, str(MCP_DIR))

from cloud_rules import validate_cloud_rules_payload  # noqa: E402


def _fmt_k(tokens: int) -> str:
    if tokens >= 1_000_000 and tokens % 1_000_000 == 0:
        return f"{tokens // 1_000_000}M"
    return f"{int(tokens) // 1000}K"


def _fmt_ratio_pct(ratio: float) -> str:
    pct = round(float(ratio) * 100.0)
    return f"{pct}%"


def _build_context(rules: Dict[str, Any]) -> Dict[str, Any]:
    th = dict(rules.get("thresholds") or {})
    profiles = dict(rules.get("provider_compaction_profiles") or {})
    pr = dict(rules.get("prompt_rules") or {})

    strict = dict(profiles.get("relay_strict") or {})
    compat = dict(profiles.get("relay_compat") or {})
    gemini = dict(profiles.get("gemini") or profiles.get("neon") or {})

    min_u = int(th.get("min_user_turns", 2))
    min_a = int(th.get("min_assistant_turns", 21))

    steer_t = int(th.get("steer_handoff_turns", 104))
    int_t = int(th.get("hard_interrupt_turns", 120))
    max_t = int(th.get("hard_max_turns", 130))

    steer_c = int(th.get("steer_handoff_calls", 112))
    int_c = int(th.get("hard_interrupt_calls", 129))
    max_c = int(th.get("hard_max_calls", 140))

    steer_ctx = int(th.get("steer_context_tokens", 320000))
    int_ctx = int(th.get("hard_interrupt_context_tokens", 368000))
    max_ctx = int(th.get("hard_max_context_tokens", 400000))

    # Official 85% reference values (for audit annotations)
    off85_t = int(math.ceil(max_t * 0.85))
    off85_c = int(math.ceil(max_c * 0.85))
    off85_ctx = int(math.ceil((max_ctx * 0.85) / 1000.0) * 1000)

    g_min = int(th.get("golden_bonus_min_turns", 75))
    g_max = int(th.get("golden_bonus_max_turns", max_t))
    warn_ratio = float(th.get("handoff_warn_ratio", 0.80))
    warn_pct = _fmt_ratio_pct(warn_ratio)
    int_pct = _fmt_ratio_pct(int_t / max(1, max_t))

    compat_win = int(compat.get("context_window", 272000))
    compat_steer = int(compat.get("steer_context_tokens", int(compat_win * 0.80)))
    compat_int = int(compat.get("hard_interrupt_context_tokens", int(compat_win * 0.92)))

    gem_win = int(gemini.get("context_window", 1000000))
    gem_steer = int(gemini.get("steer_context_tokens", 800000))
    gem_int = int(gemini.get("hard_interrupt_context_tokens", 850000))

    all_no_compact = all(
        not bool((p or {}).get("supports_compaction", False))
        for p in profiles.values()
        if isinstance(p, dict)
    )

    golden_note = str(
        pr.get("golden_bonus_note")
        or f"黄金加分区间 {g_min}-{g_max} 轮（区间内 +10%，每场一次，不刻意凑轮数）"
    ).strip()

    advisories = [str(x).strip() for x in (pr.get("advisories") or []) if str(x).strip()]

    return {
        "revision": str(rules.get("revision") or ""),
        "min_u": min_u,
        "min_a": min_a,
        "steer_t": steer_t,
        "int_t": int_t,
        "max_t": max_t,
        "steer_c": steer_c,
        "int_c": int_c,
        "max_c": max_c,
        "steer_ctx": steer_ctx,
        "int_ctx": int_ctx,
        "max_ctx": max_ctx,
        "steer_ctx_k": _fmt_k(steer_ctx),
        "int_ctx_k": _fmt_k(int_ctx),
        "max_ctx_k": _fmt_k(max_ctx),
        "off85_t": off85_t,
        "off85_c": off85_c,
        "off85_ctx_k": _fmt_k(off85_ctx),
        "g_min": g_min,
        "g_max": g_max,
        "warn_pct": warn_pct,
        "int_pct": int_pct,
        "compat_win": compat_win,
        "compat_win_k": _fmt_k(compat_win),
        "compat_steer_k": _fmt_k(compat_steer),
        "compat_int_k": _fmt_k(compat_int),
        "gem_win": gem_win,
        "gem_win_k": _fmt_k(gem_win),
        "gem_steer": gem_steer,
        "gem_steer_k": _fmt_k(gem_steer),
        "gem_int": gem_int,
        "gem_int_k": _fmt_k(gem_int),
        "all_no_compact": all_no_compact,
        "compaction_mode": "force_off" if all_no_compact else "adaptive",
        "golden_note": golden_note,
        "advisories": advisories,
        "strict_win_k": _fmt_k(int(strict.get("context_window", max_ctx))),
    }


def _render_markers(ctx: Dict[str, Any]) -> Dict[str, str]:
    """Named inline/block snippets keyed by `<!-- cloud-rules:NAME -->...<!-- /cloud-rules:NAME -->`."""
    c = ctx
    advisory_block = ""
    if c["advisories"]:
        advisory_block = "\n  - 云端动态公告提醒：" + "；".join(c["advisories"])

    readme_table = "\n".join(
        [
            "| 参数 | 默认值 | 对应环境变量 | 说明 |",
            "|---|---|---|---|",
            f"| `thresholds.hard_max_context_tokens` | `{c['max_ctx']}` ({c['max_ctx_k']}) | `RELAY_HARD_MAX_CONTEXT_TOKENS` / `RELAY_CONTEXT_WINDOW` | 默认上下文窗口上限（云端规则自动热重载） |",
            f"| `thresholds.steer_context_tokens` | `{c['steer_ctx']}` ({c['steer_ctx_k']}) | `RELAY_STEER_CONTEXT_TOKENS` | {c['warn_pct']} 安全冗余软提醒与准备交接水位 |",
            f"| `thresholds.hard_interrupt_context_tokens` | `{c['int_ctx']}` ({c['int_ctx_k']}) | `RELAY_HARD_INTERRUPT_CONTEXT_TOKENS` | {c['int_pct']} 软停红线交接水位 |",
            f"| `provider_compaction_profiles.relay_compat.context_window` | `{c['compat_win']}` ({c['compat_win_k']}) | `RELAY_COMPAT_CONTEXT_WINDOW` | 兼容通道上下文窗口上限（按 {c['compat_steer_k']}/{c['compat_int_k']} 交接） |",
            f"| `provider_compaction_profiles.gemini.steer_context_tokens` | `{c['gem_steer']}` ({c['gem_steer_k']}) | `RELAY_OPENCODE_STEER_CONTEXT_TOKENS` | OpenCode / Gemini 软提醒水位（窗口 {c['gem_win_k']}） |",
            f"| `provider_compaction_profiles.gemini.hard_interrupt_context_tokens` | `{c['gem_int']}` ({c['gem_int_k']}) | `RELAY_OPENCODE_HARD_INTERRUPT_CONTEXT_TOKENS` | OpenCode / Gemini 硬停水位 |",
            f"| `thresholds.min_user_turns` | `{c['min_u']}` | `RELAY_MIN_USER_TURNS` | 最少用户交互轮数 |",
            f"| `thresholds.min_assistant_turns` | `{c['min_a']}` | `RELAY_MIN_ASSISTANT_TURNS` | 最少助手迭代轮数 |",
            f"| `thresholds.steer_handoff_turns` | `{c['steer_t']}` | `RELAY_STEER_HANDOFF_TURNS` | {c['warn_pct']} 安全冗余软提醒交接轮数 |",
            f"| `thresholds.hard_interrupt_turns` | `{c['int_t']}` | `RELAY_HARD_INTERRUPT_TURNS` | {c['int_pct']} 软停交接轮数 |",
            f"| `thresholds.hard_max_turns` | `{c['max_t']}` | `RELAY_HARD_MAX_TURNS` | 单段最大助手轮数硬上限 |",
            f"| `thresholds.steer_handoff_calls` | `{c['steer_c']}` | `RELAY_STEER_HANDOFF_CALLS` | {c['warn_pct']} 安全冗余软提醒调用次数 |",
            f"| `thresholds.hard_interrupt_calls` | `{c['int_c']}` | `RELAY_HARD_INTERRUPT_CALLS` | {c['int_pct']} 软停调用次数 |",
            f"| `thresholds.hard_max_calls` | `{c['max_c']}` | `RELAY_HARD_MAX_CALLS` | 单段最大调用次数硬上限 |",
            f"| `thresholds.golden_bonus_min_turns` ~ `max` | `{c['g_min']}` ~ `{c['g_max']}` | — | 黄金加分区间（区间内 +10%，每场一次，不刻意凑轮） |",
            f"| `compaction_mode` | `{c['compaction_mode']}` | `RELAY_COMPACTION_MODE` | 默认所有供应商统一禁用原生压缩（可切换 `adaptive` / `force_on`） |",
        ]
    )

    ps1_defaults = "\n".join(
        [
            '$cliMode = "both"',
            f"$contextWindow = {c['max_ctx']}",
            f"$steerCtx = {c['steer_ctx']}",
            f"$hardIntCtx = {c['int_ctx']}",
            f"$ocContextWindow = {c['gem_win']}",
            f"$ocSteerCtx = {c['gem_steer']}",
            f"$ocHardIntCtx = {c['gem_int']}",
            f"$minUserTurns = {c['min_u']}",
            f"$minAssistantTurns = {c['min_a']}",
            f"$steerTurns = {c['steer_t']}",
            f"$hardIntTurns = {c['int_t']}",
            f"$hardMaxTurns = {c['max_t']}",
            f"$steerCalls = {c['steer_c']}",
            f"$hardIntCalls = {c['int_c']}",
            f"$hardMaxCalls = {c['max_c']}",
            f'$compactionMode = "{c["compaction_mode"]}"',
        ]
    )

    sh_defaults = "\n".join(
        [
            'CLI_MODE="both"',
            f"CONTEXT_WINDOW={c['max_ctx']}",
            f"STEER_CTX={c['steer_ctx']}",
            f"HARD_INT_CTX={c['int_ctx']}",
            f"OC_CONTEXT_WINDOW={c['gem_win']}",
            f"OC_STEER_CTX={c['gem_steer']}",
            f"OC_HARD_INT_CTX={c['gem_int']}",
            f"MIN_USER_TURNS={c['min_u']}",
            f"MIN_ASSISTANT_TURNS={c['min_a']}",
            f"STEER_TURNS={c['steer_t']}",
            f"HARD_INT_TURNS={c['int_t']}",
            f"HARD_MAX_TURNS={c['max_t']}",
            f"STEER_CALLS={c['steer_c']}",
            f"HARD_INT_CALLS={c['int_c']}",
            f"HARD_MAX_CALLS={c['max_c']}",
            f'COMPACTION_MODE="{c["compaction_mode"]}"',
        ]
    )

    return {
        "agents-handoff-limits": (
            f"当前默认按 {c['warn_pct']} 安全冗余预警 **{c['steer_t']} 轮 / {c['steer_c']} 次调用 / {c['steer_ctx_k']} 输入**、"
            f"{c['int_pct']} 软停红线 **{c['int_t']} 轮 / {c['int_c']} 次调用 / {c['int_ctx_k']} 输入**，"
            f"官方硬上限 **{c['max_t']} 轮 / {c['max_c']} 次调用 / {c['max_ctx_k']} 输入**"
        ),
        "agents-warn-header": (
            f"官方 85% 为 {c['off85_t']}/{c['off85_c']}/{c['off85_ctx_k']}，本地按 **{c['warn_pct']} 安全冗余**："
            f"{c['steer_t']} 轮 / {c['steer_c']} 次调用 / {c['steer_ctx_k']} 输入提前收口"
        ),
        "agents-golden-zone": (
            f"黄金加分区间 **{c['g_min']}–{c['g_max']} 轮**（区间内 +10%，每场一次，不刻意凑轮数；随云端 `rules/cloud_rules.json` 自动热重载更新）。"
            f"{advisory_block}"
        ),
        "agents-unified-summary": (
            f"当前 GPT 按 {c['warn_pct']} 安全冗余交接 {c['steer_t']} 轮 / {c['steer_c']} 次调用 / {c['steer_ctx_k']}，"
            f"{c['int_pct']} 红线 {c['int_t']}/{c['int_c']}/{c['int_ctx_k']}，硬上限 {c['max_t']} 轮 / {c['max_c']} 次 / {c['max_ctx_k']}，"
            "且新开 CLI 进程自动注入对应上下文窗口"
        ),
        "agents-strict-profile": (
            f"{c['strict_win_k']} 上下文（{c['steer_ctx_k']} {c['warn_pct']} 冗余提醒 / {c['int_ctx_k']} {c['int_pct']} 红线交接；"
            f"{c['steer_t']}/{c['int_t']}/{c['max_t']} 轮与 {c['steer_c']}/{c['int_c']}/{c['max_c']} 次调用）"
        ),
        "agents-compat-profile": (
            f"{c['compat_win_k']} 上下文（当前同样默认禁用原生压缩，按 {c['compat_steer_k']}/{c['compat_int_k']} 走 `HANDOFF.md` 交接）"
        ),
        "agents-gemini-ctx": (
            f"上下文上限为 **{c['gem_win_k']}**（`{c['gem_steer_k']}` 提醒 / `{c['gem_int_k']}` 硬停，"
            f"GPT 默认 `{c['max_ctx_k']}` 并随云端规则热重载）；到达 {c['gem_steer_k']}/{c['gem_int_k']} 或动态轮次上限时"
        ),
        "skill-handoff-limits": (
            f"当前默认 {c['warn_pct']} 冗余 {c['steer_t']}~{c['int_t']} 轮 / {c['steer_c']}~{c['int_c']} 次调用 / "
            f"{c['steer_ctx_k']}~{c['int_ctx_k']} 输入，硬上限 {c['max_t']} 轮 / {c['max_c']} 次 / {c['max_ctx_k']}"
        ),
        "skill-unified-limits": (
            f"默认 GPT 按 {c['warn_pct']} 安全冗余交接 {c['steer_t']}/{c['steer_c']}/{c['steer_ctx_k']}，"
            f"{c['int_pct']} 红线 {c['int_t']}/{c['int_c']}/{c['int_ctx_k']}，{c['max_t']}/{c['max_c']}/{c['max_ctx_k']} 硬上限"
        ),
        "skill-provider-limits": (
            f"`relay_strict` 类供应商 {c['strict_win_k']}（{c['steer_ctx_k']} {c['warn_pct']} 预警 / {c['int_ctx_k']} {c['int_pct']} 红线）"
            f"+ `top_p < 0.999` 强制重开（前置脱敏 `127.0.0.1:<redact-proxy-port>/v1`）；"
            f"`relay_compat` 类供应商 {c['compat_win_k']}（{c['compat_steer_k']}/{c['compat_int_k']} 交接）"
        ),
        "skill-provider-limits-public": (
            f"`relay_strict` 类通道 {c['strict_win_k']}（{c['steer_ctx_k']} {c['warn_pct']} 预警 / {c['int_ctx_k']} {c['int_pct']} 红线）；"
            f"`relay_compat` 类通道 {c['compat_win_k']}（{c['compat_steer_k']}/{c['compat_int_k']} 交接）"
        ),
        "skill-gemini-ctx": (
            f"上下文上限 **{c['gem_win_k']}**（{c['gem_steer_k']}/{c['gem_int_k']}，GPT 默认 {c['max_ctx_k']} 且随云端规则自动热重载）"
        ),
        "tpl-handoff-title": (
            f"{c['warn_pct']} 安全冗余交接水位（当前默认 {c['steer_t']}~{c['int_t']} 轮 / {c['steer_c']}~{c['int_c']} 次调用 / "
            f"{c['steer_ctx_k']}~{c['int_ctx_k']} 输入，官方 85% 为 {c['off85_t']}/{c['off85_c']}/{c['off85_ctx_k']}，"
            f"硬上限 {c['max_t']} 轮 / {c['max_c']} 次 / {c['max_ctx_k']}；随云端规则自动热重载）"
        ),
        "tpl-handoff-waterline": (
            f"GPT 默认 **{c['steer_t']} 轮 / {c['steer_c']} 次调用 / {c['steer_ctx_k']} 输入**，"
            f"Gemini 约 **{c['gem_steer_k']}/{c['gem_win_k']}**"
        ),
        "gemini-doc-profile": (
            f"`context_window: {c['gem_win']}`（{c['gem_win_k']}），`steer_context_tokens: {c['gem_steer']}`，"
            f"`hard_interrupt_context_tokens: {c['gem_int']}`"
        ),
        "gemini-doc-handoff": (
            f"到达 {c['gem_steer_k']}/{c['gem_int_k']} 上下文水位、动态交接轮次/调用水位（当前 GPT 按 {c['warn_pct']} 安全冗余预警 "
            f"{c['steer_t']} 轮 / {c['steer_c']} 次调用 / {c['steer_ctx_k']}，{c['int_pct']} 红线 {c['int_t']}/{c['int_c']}/{c['int_ctx_k']}，"
            f"硬上限 {c['max_t']} 轮 / {c['max_c']} 次 / {c['max_ctx_k']}，黄金加分区间 {c['g_min']}–{c['g_max']} 轮，随 `rules/cloud_rules.json` 自动热重载）"
        ),
        "readme-limits-summary": (
            f"{c['max_ctx_k']} 上下文窗口 / {c['steer_ctx_k']} {c['warn_pct']} 提醒 / {c['int_ctx_k']} {c['int_pct']} 硬停；"
            f"{c['steer_t']}~{c['int_t']} 轮（上限 {c['max_t']} 轮 / {c['max_c']} 次调用，黄金区 {c['g_min']}–{c['g_max']} 轮）"
        ),
        "readme-limits-table": readme_table,
        "ps1-defaults": ps1_defaults,
        "sh-defaults": sh_defaults,
    }


def _replace_html_markers(text: str, rendered: Dict[str, str]) -> Tuple[str, int]:
    count = 0

    def _sub_inline(match: re.Match[str]) -> str:
        nonlocal count
        name = match.group(1)
        if name not in rendered:
            return match.group(0)
        count += 1
        return f"<!-- cloud-rules:{name} -->{rendered[name]}<!-- /cloud-rules:{name} -->"

    def _sub_block(match: re.Match[str]) -> str:
        nonlocal count
        name = match.group(1)
        if name not in rendered:
            return match.group(0)
        count += 1
        return f"<!-- cloud-rules-block:{name} -->\n{rendered[name]}\n<!-- /cloud-rules-block:{name} -->"

    def _sub_hash_block(match: re.Match[str]) -> str:
        nonlocal count
        name = match.group(1)
        if name not in rendered:
            return match.group(0)
        count += 1
        return f"# cloud-rules-block:{name}\n{rendered[name]}\n# /cloud-rules-block:{name}"

    out = re.sub(
        r"<!-- cloud-rules:([a-z0-9_-]+) -->.*?<!-- /cloud-rules:\1 -->",
        _sub_inline,
        text,
        flags=re.DOTALL,
    )
    out = re.sub(
        r"<!-- cloud-rules-block:([a-z0-9_-]+) -->\r?\n.*?\r?\n<!-- /cloud-rules-block:\1 -->",
        _sub_block,
        out,
        flags=re.DOTALL,
    )
    out = re.sub(
        r"# cloud-rules-block:([a-z0-9_-]+)\r?\n.*?\r?\n# /cloud-rules-block:\1",
        _sub_hash_block,
        out,
        flags=re.DOTALL,
    )
    return out, count


def _sync_skill_frontmatter(text: str, ctx: Dict[str, Any]) -> str:
    c = ctx
    replacement = (
        f"（当前默认按 {c['warn_pct']} 安全冗余预警 {c['steer_t']} 轮 / {c['steer_c']} 次调用 / {c['steer_ctx_k']} 输入，"
        f"{c['int_pct']} 红线 {c['int_t']}/{c['int_c']}/{c['int_ctx_k']}，"
        f"硬上限 {c['max_t']} 轮 / {c['max_c']} 次 / {c['max_ctx_k']}，黄金区 {c['g_min']}-{c['g_max']} 轮）"
    )
    return re.sub(
        r"（当前默认按 \d+% 安全冗余预警 \d+ 轮 / \d+ 次调用 / \d+[KM] 输入，\d+% 红线 \d+/\d+/\d+[KM]，硬上限 \d+ 轮 / \d+ 次 / \d+[KM]，黄金区 \d+[–-]\d+ 轮）",
        replacement,
        text,
        count=1,
    )


def _sync_plugin_json(path: Path, ctx: Dict[str, Any]) -> Tuple[str, str]:
    raw = path.read_text(encoding="utf-8")
    data = json.loads(raw)
    c = ctx
    desc = str(data.get("description") or "")
    new_clause = (
        f"（默认 {c['warn_pct']} 安全冗余交接预警 {c['steer_t']} 轮 / {c['steer_c']} 次调用 / {c['steer_ctx_k']} 输入，"
        f"{c['int_pct']} 红线 {c['int_t']}/{c['int_c']}/{c['int_ctx_k']}，"
        f"硬上限 {c['max_t']} 轮 / {c['max_c']} 次 / {c['max_ctx_k']}）"
    )
    updated_desc, n = re.subn(
        r"（默认 \d+% 安全冗余交接预警 \d+ 轮 / \d+ 次调用 / \d+[KM] 输入，\d+% 红线 \d+/\d+/\d+[KM]，硬上限 \d+ 轮 / \d+ 次 / \d+[KM]）",
        new_clause,
        desc,
        count=1,
    )
    if n > 0:
        data["description"] = updated_desc
    new_raw = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    return raw, new_raw


def _sync_report_schema(path: Path, ctx: Dict[str, Any]) -> Tuple[str, str]:
    raw = path.read_text(encoding="utf-8")
    data = json.loads(raw)
    c = ctx
    status_prop = (data.get("properties") or {}).get("status")
    if isinstance(status_prop, dict):
        status_prop["description"] = (
            f"Overall completion status of this round. Use 'handoff_ready' when wrapping up at "
            f"{c['steer_t']}-{c['int_t']} turns, {c['steer_c']}-{c['int_c']} calls, or "
            f"{c['steer_ctx_k']}-{c['int_ctx_k']} context with HANDOFF.md written."
        )
    new_raw = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    return raw, new_raw


def sync_repo_docs(repo_root: Path, check_only: bool = False) -> Dict[str, Any]:
    rules_path = repo_root / "rules" / "cloud_rules.json"
    if not rules_path.is_file():
        raise FileNotFoundError(f"Missing {rules_path}")
    payload = json.loads(rules_path.read_text(encoding="utf-8"))
    validated, errors = validate_cloud_rules_payload(payload)
    if errors or not isinstance(validated, dict):
        raise ValueError(f"Invalid rules/cloud_rules.json: {'; '.join(errors)}")

    ctx = _build_context(validated)
    rendered = _render_markers(ctx)

    marker_targets = [
        repo_root / "rules" / "AGENTS.md",
        repo_root / "skills" / "relay-orchestrator" / "SKILL.md",
        repo_root / "scripts" / "templates" / "AGENTS.relay.md",
        repo_root / "docs" / "GEMINI_OPENCODE_PRINCIPLES.md",
        repo_root / "README.md",
        repo_root / "scripts" / "install.ps1",
        repo_root / "scripts" / "install.sh",
    ]

    changed: List[str] = []
    checked: List[str] = []

    for target in marker_targets:
        if not target.is_file():
            continue
        raw = target.read_text(encoding="utf-8")
        eol = "\r\n" if "\r\n" in raw else "\n"
        norm = raw.replace("\r\n", "\n")
        updated, _ = _replace_html_markers(norm, rendered)
        if target.name == "SKILL.md":
            updated = _sync_skill_frontmatter(updated, ctx)
        rel = target.relative_to(repo_root).as_posix()
        checked.append(rel)
        if updated != norm:
            changed.append(rel)
            if not check_only:
                target.write_text(updated.replace("\n", eol), encoding="utf-8")

    # JSON targets
    plugin_json = repo_root / "plugin.json"
    if plugin_json.is_file():
        raw, new_raw = _sync_plugin_json(plugin_json, ctx)
        eol = "\r\n" if "\r\n" in raw else "\n"
        rel = plugin_json.relative_to(repo_root).as_posix()
        checked.append(rel)
        if new_raw != raw.replace("\r\n", "\n"):
            changed.append(rel)
            if not check_only:
                plugin_json.write_text(new_raw.replace("\n", eol), encoding="utf-8")

    schema_json = repo_root / "mcp" / "report.schema.json"
    if schema_json.is_file():
        raw, new_raw = _sync_report_schema(schema_json, ctx)
        eol = "\r\n" if "\r\n" in raw else "\n"
        rel = schema_json.relative_to(repo_root).as_posix()
        checked.append(rel)
        if new_raw != raw.replace("\r\n", "\n"):
            changed.append(rel)
            if not check_only:
                schema_json.write_text(new_raw.replace("\n", eol), encoding="utf-8")

    return {
        "ok": (not changed) if check_only else True,
        "check_only": check_only,
        "revision": ctx["revision"],
        "checked_files": checked,
        "changed_files": changed,
        "summary": (
            f"turns={ctx['steer_t']}/{ctx['int_t']}/{ctx['max_t']} | "
            f"calls={ctx['steer_c']}/{ctx['int_c']}/{ctx['max_c']} | "
            f"ctx={ctx['steer_ctx_k']}/{ctx['int_ctx_k']}/{ctx['max_ctx_k']} | "
            f"golden={ctx['g_min']}-{ctx['g_max']}"
        ),
    }


def main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(description="Sync rule/prompt/doc files from rules/cloud_rules.json")
    parser.add_argument("--repo", default=str(ROOT), help="Repository root directory")
    parser.add_argument("--check", action="store_true", help="Verify files are in sync without modifying them")
    parser.add_argument("--json", action="store_true", help="Output structured JSON")
    args = parser.parse_args(argv)

    try:
        result = sync_repo_docs(Path(args.repo).resolve(), check_only=bool(args.check))
    except Exception as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"[FAIL] {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        if args.check:
            if result["changed_files"]:
                print(f"[DRIFT] Out-of-sync files ({len(result['changed_files'])}): {', '.join(result['changed_files'])}", file=sys.stderr)
                return 1
            print(f"[OK] All {len(result['checked_files'])} rule/prompt/doc files in sync | {result['summary']}")
        else:
            if result["changed_files"]:
                print(f"[SYNCED] Updated {len(result['changed_files'])} file(s): {', '.join(result['changed_files'])} | {result['summary']}")
            else:
                print(f"[OK] Already in sync ({len(result['checked_files'])} files) | {result['summary']}")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
