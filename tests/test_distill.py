"""Unit tests for the two-stage distillation pipeline using mock LLM calls."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import tempfile
import unittest

from scripts.distill import (
    append_daily_digest,
    refresh_index_md,
    run_stage1_tagging,
    run_stage2_compile,
)
from scripts.schema import Document
from scripts.storage import KBStorage


class TestDistillPipeline(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="tk_distill_test_"))
        self.storage = KBStorage(self.tmp)
        self.storage.upsert_documents(
            [
                Document(
                    id="wechat:art1",
                    source="wechat",
                    published_at="2026-03-08",
                    title="掌控信息，而不是被信息掌控",
                    body="建立高信噪比的信息源，而不是被动刷算法推荐流。",
                    url="https://tombkeeper.io/wechat/art1",
                ),
                Document(
                    id="weibo:w1",
                    source="weibo",
                    published_at="2026-12-06 12:00",
                    body="今天天气不错。",
                    url="https://tombkeeper.io/weibo/w1",
                ),
            ]
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_dry_run_and_two_stage_distillation(self) -> None:
        calls: list[str] = []

        def mock_llm(sys_p: str, usr_p: str, model: str) -> str:
            calls.append(model)
            if "严格输出 JSON 数组" in sys_p:
                return (
                    "```json\n"
                    + json.dumps(
                        [
                            {
                                "id": "wechat:art1",
                                "value_score": 5,
                                "topics": ["信息管理与阅读"],
                                "entities": ["信息流"],
                                "takeaway": "主动筛选高信噪比信源，避免被推荐算法牵着走",
                            },
                            {
                                "id": "weibo:w1",
                                "value_score": 1,
                                "topics": ["其他"],
                                "entities": [],
                                "takeaway": "日常天气随感",
                            },
                        ],
                        ensure_ascii=False,
                    )
                    + "\n```"
                )
            return (
                "# 信息管理与阅读\n\n"
                "## 专题导览\n"
                "TK 强调主动掌控信源质量，而非被动消费算法信息流。\n\n"
                "## 核心方法论与第一性原理\n"
                "- 构建高信噪比信源 [2026-03-08 | wechat:art1]\n"
            )

        # Dry run must not invoke LLM
        dry = run_stage1_tagging(self.storage, llm_fn=mock_llm, model="fast", dry_run=True)
        self.assertEqual(dry["pending_count"], 2)
        self.assertEqual(len(calls), 0)

        # Stage 1 real run (mocked)
        s1 = run_stage1_tagging(self.storage, llm_fn=mock_llm, model="fast", dry_run=False)
        self.assertEqual(s1["tagged_count"], 2)
        self.assertEqual(s1["new_high_value_topics"], ["信息管理与阅读"])

        # Stage 2 compile
        s2 = run_stage2_compile(
            self.storage,
            llm_fn=mock_llm,
            model="strong",
            target_topics=["信息管理与阅读"],
            dry_run=False,
        )
        self.assertEqual(s2["compiled_files"], ["information-management.md"])
        topic_file = self.tmp / "distilled" / "topics" / "information-management.md"
        self.assertTrue(topic_file.exists())
        self.assertIn("2026-03-08 | wechat:art1", topic_file.read_text(encoding="utf-8"))

        # Daily digest & INDEX.md
        digest = append_daily_digest(self.storage, ["wechat:art1", "weibo:w1"])
        self.assertIsNotNone(digest)
        self.assertTrue(digest.exists())

        index_md = refresh_index_md(self.storage)
        index_text = index_md.read_text(encoding="utf-8")
        self.assertIn("信息管理与阅读", index_text)
        self.assertIn("topics/information-management.md", index_text)


if __name__ == "__main__":
    unittest.main()
