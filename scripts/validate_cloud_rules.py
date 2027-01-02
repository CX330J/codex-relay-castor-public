#!/usr/bin/env python3
"""Standalone validator for `rules/cloud_rules.json`.

Intended to be executed by Muse (or CI / maintainers) before committing & pushing
any cloud rule updates to GitHub so malformed or unsafe payloads are never published.

Usage:
    python scripts/validate_cloud_rules.py [rules/cloud_rules.json]
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MCP_DIR = ROOT / "mcp"
if str(MCP_DIR) not in sys.path:
    sys.path.insert(0, str(MCP_DIR))

from cloud_rules import validate_cloud_rules_payload


def main(argv: list[str]) -> int:
    target = Path(argv[1]).resolve() if len(argv) > 1 else (ROOT / "rules" / "cloud_rules.json")
    if not target.is_file():
        print(f"[FAIL] File not found: {target}", file=sys.stderr)
        return 2
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"[FAIL] Invalid JSON in {target}: {exc}", file=sys.stderr)
        return 2

    sanitized, errors = validate_cloud_rules_payload(raw)
    if errors or sanitized is None:
        print(f"[FAIL] Cloud rules validation failed ({len(errors)} error(s)):", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    th = sanitized.get("thresholds") or {}
    print(
        "[OK] Valid cloud_rules.json | "
        f"revision={sanitized.get('revision')} | "
        f"turns={th.get('steer_handoff_turns')}/{th.get('hard_interrupt_turns')}/{th.get('hard_max_turns')} | "
        f"calls={th.get('steer_handoff_calls')}/{th.get('hard_interrupt_calls')}/{th.get('hard_max_calls')} | "
        f"ctx={int(th.get('steer_context_tokens', 0)) // 1000}K/"
        f"{int(th.get('hard_interrupt_context_tokens', 0)) // 1000}K/"
        f"{int(th.get('hard_max_context_tokens', 0)) // 1000}K | "
        f"golden={th.get('golden_bonus_min_turns')}-{th.get('golden_bonus_max_turns')}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
