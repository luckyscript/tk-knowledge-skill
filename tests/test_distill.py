"""Unit tests for the two-stage distillation pipeline using mock LLM calls."""

from __future__ import annotations

import json
import os
from pathlib import Path
from datetime import datetime, timedelta
import shutil
import tempfile
import unittest
from unittest.mock import patch

from scripts.distill import (
    StdlibLLMClient,
    append_daily_digest,
    extract_json_array,
    refresh_index_md,
    run_stage1_tagging,
    run_stage2_compile,
)
from scripts.schema import CST, Document, TagRecord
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
                    published_at=(datetime.now(CST) - timedelta(days=1)).strftime("%Y-%m-%d %H:%M"),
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

    def test_bailian_preset_and_think_tag_stripping(self) -> None:
        # Auto-select bailian when only DASHSCOPE_API_KEY is set
        with patch.dict(os.environ, {"DASHSCOPE_API_KEY": "sk-test-bailian"}, clear=True):
            client = StdlibLLMClient()
            self.assertEqual(client.provider, "bailian")
            self.assertEqual(client.api_key, "sk-test-bailian")
            self.assertEqual(client.base_url, "https://dashscope.aliyuncs.com/compatible-mode/v1")
            self.assertEqual(client.fast_model, "qwen-turbo")
            self.assertEqual(client.strong_model, "qwen-plus")

        # Alias "dashscope" with custom workspace URL & model override
        with patch.dict(
            os.environ,
            {
                "TK_LLM_PROVIDER": "dashscope",
                "TK_LLM_API_KEY": "sk-ws-key",
                "TK_LLM_BASE_URL": "https://ws-123.cn-beijing.maas.aliyuncs.com/compatible-mode/v1/",
                "TK_LLM_MODEL_STRONG": "qwen-max",
            },
            clear=True,
        ):
            client2 = StdlibLLMClient()
            self.assertEqual(client2.provider, "bailian")
            self.assertEqual(client2.base_url, "https://ws-123.cn-beijing.maas.aliyuncs.com/compatible-mode/v1")
            self.assertEqual(client2.fast_model, "qwen-turbo")
            self.assertEqual(client2.strong_model, "qwen-max")

        # Strip <think>...</think> blocks from reasoning models
        raw = '<think>分析一下这条微博...</think>\n[{"id": "weibo:w1", "value_score": 4}]'
        parsed = extract_json_array(raw)
        self.assertEqual(parsed[0]["id"], "weibo:w1")
        self.assertEqual(parsed[0]["value_score"], 4)

    def test_content_filter_bisect_isolation(self) -> None:
        self.storage.upsert_documents(
            [
                Document(
                    id="weibo:ok1",
                    source="weibo",
                    published_at="2026-10-01 10:00",
                    body="正常的技术讨论",
                    url="https://tombkeeper.io/weibo/ok1",
                ),
                Document(
                    id="weibo:sensitive",
                    source="weibo",
                    published_at="2026-10-02 10:00",
                    body="TRIGGER_FILTER_KEYWORD 触发风控的帖子",
                    url="https://tombkeeper.io/weibo/sensitive",
                ),
                Document(
                    id="weibo:ok2",
                    source="weibo",
                    published_at="2026-10-03 10:00",
                    body="正常的阅读心得",
                    url="https://tombkeeper.io/weibo/ok2",
                ),
            ]
        )

        def filtering_llm(sys_p: str, usr_p: str, model: str) -> str:
            if "TRIGGER_FILTER_KEYWORD" in usr_p:
                raise RuntimeError(
                    'LLM API (bailian) error 400: {"error":{"code":"data_inspection_failed","message":"Input text data may contain inappropriate content."}}'
                )
            # Parse doc IDs requested in user prompt and return valid tags
            ids = []
            for candidate in ("wechat:art1", "weibo:w1", "weibo:ok1", "weibo:ok2"):
                if f'"{candidate}"' in usr_p:
                    ids.append(candidate)
            return json.dumps(
                [
                    {
                        "id": cid,
                        "value_score": 4,
                        "topics": ["思维模型与认知"],
                        "entities": [],
                        "takeaway": f"提炼 {cid}",
                    }
                    for cid in ids
                ],
                ensure_ascii=False,
            )

        res = run_stage1_tagging(self.storage, llm_fn=filtering_llm, model="qwen3.8-flash", batch_size=5)
        self.assertEqual(res["filtered_ids"], ["weibo:sensitive"])
        self.assertEqual(res["tagged_count"], 5)

        tags = self.storage.load_all_tags()
        self.assertEqual(tags["weibo:sensitive"].model, "qwen3.8-flash:filtered")
        self.assertEqual(tags["weibo:ok1"].value_score, 4)
        self.assertEqual(tags["weibo:ok2"].value_score, 4)

        # Stage-2 compile also skips content-filtered topics gracefully without crashing
        def always_filter_compile(sys_p: str, usr_p: str, model: str) -> str:
            raise RuntimeError('LLM API (bailian) error 400: {"error":{"code":"data_inspection_failed"}}')

        c_res = run_stage2_compile(self.storage, llm_fn=always_filter_compile, model="qwen4-max")
        self.assertEqual(c_res["compiled_files"], [])
        self.assertIn("思维模型与认知", c_res["skipped_filtered_topics"])

    def test_incremental_compile_only_sends_new_docs(self) -> None:
        # Pre-seed an existing topic file + 2 old docs + 1 new doc
        self.storage.ensure_dirs()
        topic_path = self.storage.topics_dir / "ai-llm.md"
        topic_path.write_text("# AI与大模型\n\n## 专题导览\n旧版导览。\n", encoding="utf-8")
        self.storage.upsert_documents(
            [
                Document(id="weibo:old1", source="weibo", published_at="2025-01-01 10:00", body="OLD_DOC_MARKER_1", url="https://tombkeeper.io/weibo/old1"),
                Document(id="weibo:old2", source="weibo", published_at="2025-02-01 10:00", body="OLD_DOC_MARKER_2", url="https://tombkeeper.io/weibo/old2"),
                Document(id="weibo:new1", source="weibo", published_at="2026-12-09 10:00", body="NEW_DOC_MARKER_1", url="https://tombkeeper.io/weibo/new1"),
            ]
        )
        self.storage.upsert_tags(
            [
                TagRecord(id="weibo:old1", value_score=5, topics=["AI与大模型"], takeaway="旧观点1"),
                TagRecord(id="weibo:old2", value_score=5, topics=["AI与大模型"], takeaway="旧观点2"),
                TagRecord(id="weibo:new1", value_score=5, topics=["AI与大模型"], takeaway="今日新观点"),
            ],
            {"weibo:old1": "2025-01", "weibo:old2": "2025-02", "weibo:new1": "2026-12"},
        )

        seen_prompts: list[str] = []

        def capture_llm(sys_p: str, usr_p: str, model: str) -> str:
            seen_prompts.append(usr_p)
            return "# AI与大模型\n\n## 专题导览\n已融合新观点 [2026-12-09 | weibo:new1]。\n"

        res = run_stage2_compile(
            self.storage,
            llm_fn=capture_llm,
            model="qwen4-max",
            target_topics=["AI与大模型"],
            incremental=True,
            only_doc_ids={"weibo:new1"},
        )
        self.assertEqual(res["topics_matched"]["AI与大模型"]["entries"], 1)
        self.assertEqual(len(seen_prompts), 1)
        self.assertIn("NEW_DOC_MARKER_1", seen_prompts[0])
        self.assertNotIn("OLD_DOC_MARKER_1", seen_prompts[0])
        self.assertNotIn("OLD_DOC_MARKER_2", seen_prompts[0])

    def test_since_days_filters_historical_backlog(self) -> None:
        self.storage.upsert_documents(
            [
                Document(
                    id="weibo:ancient",
                    source="weibo",
                    published_at="2015-01-01 10:00",
                    body="十年前的老帖子",
                    url="https://tombkeeper.io/weibo/ancient",
                )
            ]
        )
        res = run_stage1_tagging(
            self.storage,
            llm_fn=lambda s, u, m: "[]",
            model="fast",
            since_days=14,
            dry_run=True,
        )
        # Only weibo:w1 (2026-12-06) is within 14 days; 2015-01-01 and 2026-03-08 are skipped
        self.assertEqual(res["pending_count"], 1)


if __name__ == "__main__":
    unittest.main()
