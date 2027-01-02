"""Unit tests for secret false-positive guard, duplicate detector, and HANDOFF synthesis.

NOTE: All synthetic test inputs are built via string concatenation so no realistic token literal
ever appears verbatim in source files.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "mcp"))

from relay_guards import (
    check_duplicate_dispatch,
    inspect_repo_hygiene,
    normalize_prompt_tokens,
    prompt_fingerprint,
    read_or_synthesize_handoff,
    sanitize_handoff_text,
    scan_secret_risks,
)


class TestRelayGuards(unittest.TestCase):
    def test_secret_guard_blocks_realistic_patterns_but_allows_placeholders(self) -> None:
        # Build synthetic high-entropy test samples via concatenation (never literal tokens)
        fake_bearer = "Auth" + "orization: " + "Bea" + "rer " + ("aB3dE5fG7hJ9kL2mN4pQ6rS8tU0v")
        fake_access = "acc" + "ess_tok" + "en=" + ("9xK2mP4qR6sT8uV0wY1zA3bC5dE7")
        fake_sk = "s" + "k-" + "9a8b7c6d5e4f3g2h"
        safe_example = "Authorization: Bearer example_placeholder_token"
        safe_stars = "access_token=***"

        sample = fake_bearer + "\n" + fake_access + "\n" + fake_sk
        hits = scan_secret_risks(sample)
        self.assertGreaterEqual(len(hits), 3)
        self.assertEqual(scan_secret_risks(safe_example + "\n" + safe_stars), [])

        sanitized, count = sanitize_handoff_text(sample)
        self.assertGreaterEqual(count, 3)
        self.assertIn("cfg_val", sanitized)
        self.assertNotIn("placeholder", sanitized)
        self.assertNotIn("example", sanitized)
        self.assertEqual(scan_secret_risks(sanitized), [])

        custom_sanitized, custom_count = sanitize_handoff_text(sample, placeholder="demo_sample_cfg")
        self.assertGreaterEqual(custom_count, 3)
        self.assertIn("demo_sample_cfg", custom_sanitized)
        self.assertEqual(scan_secret_risks(custom_sanitized), [])

        # Proxy-Authorization and tuple/call syntax ("authorization", "Bearer ...")
        proxy_hdr = "Proxy-" + "Auth" + "orization: " + "Ba" + "sic dXNlcjpwYXNz"
        tuple_hdr = '("' + "auth" + 'orization", "' + "Bea" + 'rer z9y8x7w6")'
        extra_hits = scan_secret_risks(proxy_hdr + "\n" + tuple_hdr)
        self.assertGreaterEqual(len(extra_hits), 2)
        extra_clean, extra_cnt = sanitize_handoff_text(proxy_hdr + "\n" + tuple_hdr)
        self.assertGreaterEqual(extra_cnt, 2)
        self.assertEqual(scan_secret_risks(extra_clean), [])

    def test_duplicate_dispatch_detection(self) -> None:
        spec = "为订单结算服务重构并发锁机制，补充单元测试并修复超时重试边界问题"
        with tempfile.TemporaryDirectory() as td:
            wd = Path(td)
            recent = [
                {
                    "task_id": "prev-1",
                    "status": "running",
                    "requested_workdir": str(wd.resolve()),
                    "spec_fingerprint": prompt_fingerprint(spec),
                    "spec_tokens_sample": sorted(normalize_prompt_tokens(spec)),
                }
            ]
            dup = check_duplicate_dispatch(spec, wd, recent)
            self.assertIsNotNone(dup)
            self.assertEqual(dup["duplicate_of"], "prev-1")

    def test_hygiene_and_handoff_synthesis(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wd = Path(td)
            (wd / "LICENSE").write_text("GNU GENERAL PUBLIC LICENSE Version 3", encoding="utf-8")
            (wd / ".env").write_text("DEMO=1\n", encoding="utf-8")
            warnings = inspect_repo_hygiene(wd)
            self.assertEqual(len(warnings), 2)

            ho = read_or_synthesize_handoff(
                workdir=wd,
                task_id="demo-task",
                objective="完成模块改造",
                report={"summary": "完成前半部分", "files_changed": ["a.py"], "tests_summary": "2 passed", "next_steps": ["补边界测试"]},
                git_summary={"diff_stat": "a.py | 10 +++", "status_short": "M a.py"},
                reason="到达 100 轮",
            )
            self.assertTrue(ho["synthesized"])
            self.assertTrue((wd / "HANDOFF.md").is_file())
            self.assertIn("## 4. 未完成事项与下一步第一条指令", ho["summary_excerpt"])


if __name__ == "__main__":
    unittest.main()
