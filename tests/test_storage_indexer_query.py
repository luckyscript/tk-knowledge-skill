"""Unit tests for plain-text storage, auto-rebuilding SQLite FTS5 index, and query CLI."""

from __future__ import annotations

from pathlib import Path
import shutil
import tempfile
import unittest

from scripts.indexer import ensure_index
from scripts.query import get_stats, search_docs, show_doc, timeline_docs
from scripts.schema import Document, TagRecord
from scripts.storage import KBStorage


class TestStorageIndexerQuery(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="tk_kb_test_"))
        self.storage = KBStorage(self.tmp)
        self.sample_docs = [
            Document(
                id="weibo:1001",
                source="weibo",
                published_at="2020-05-10 09:00",
                is_original=True,
                retweet_by_tk_count=3,
                body="学习网络安全要从底层原理入手，不要只背工具命令。",
                url="https://tombkeeper.io/weibo/1001",
            ),
            Document(
                id="weibo:2002",
                source="weibo",
                published_at="2025-08-20 12:47",
                is_original=False,
                body="#速成疗愈师生意经#",
                quoted_author="tombkeeper",
                quoted_at="2025-08-20 12:47",
                quoted_body="任何时候，只要看到“疗愈”两个字，赶紧躲着走。",
                quoted_retweet_by_tk_count=4,
                url="https://tombkeeper.io/weibo/2002",
            ),
            Document(
                id="wechat:abc123",
                source="wechat",
                published_at="2026-03-08",
                is_original=True,
                title="掌控信息，而不是被信息掌控",
                body="AI 时代信息过载更严重，必须建立自己的信息筛选与网络安全判断框架。CVE_2026_0001。",
                image_desc="配图展示信息过滤漏斗示意图。",
                has_images=True,
                url="https://tombkeeper.io/wechat/abc123",
                source_url="https://mp.weixin.qq.com/s/test",
            ),
        ]

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_idempotent_upsert_and_markdown_roundtrip(self) -> None:
        s1 = self.storage.upsert_documents(self.sample_docs)
        self.assertEqual(s1["added"], 3)

        # Re-upserting identical records should report unchanged
        s2 = self.storage.upsert_documents(self.sample_docs)
        self.assertEqual(s2["added"], 0)
        self.assertEqual(s2["updated"], 0)
        self.assertEqual(s2["unchanged"], 3)

        # Confirm plain-text files exist in expected partitions
        self.assertTrue((self.tmp / "raw" / "weibo" / "2020-05.jsonl").exists())
        self.assertTrue((self.tmp / "raw" / "weibo" / "2025-08.jsonl").exists())
        self.assertTrue((self.tmp / "raw" / "articles" / "wechat" / "2026-03-08_abc123.md").exists())

        loaded = {d.id: d for d in self.storage.iter_documents()}
        self.assertEqual(len(loaded), 3)
        self.assertEqual(loaded["wechat:abc123"].title, "掌控信息，而不是被信息掌控")
        self.assertIn("信息过滤漏斗", loaded["wechat:abc123"].image_desc or "")

    def test_zero_migration_auto_rebuild_and_fts_search(self) -> None:
        self.storage.upsert_documents(self.sample_docs)
        self.storage.upsert_tags(
            [
                TagRecord(
                    id="weibo:1001",
                    value_score=5,
                    topics=["网络安全与漏洞研究", "学习方法与个人成长"],
                    entities=["网络安全"],
                    takeaway="安全学习应重视底层原理而非死记工具命令",
                    model="mock",
                ),
                TagRecord(
                    id="wechat:abc123",
                    value_score=5,
                    topics=["信息管理与阅读", "AI与大模型"],
                    entities=["AI", "CVE_2026_0001"],
                    takeaway="建立主动信息过滤框架，避免被算法和信息流掌控",
                    model="mock",
                ),
            ],
            {"weibo:1001": "2020-05", "wechat:abc123": "2026-03"},
        )

        # First build
        info1 = ensure_index(self.storage)
        self.assertTrue(info1["rebuilt"])
        self.assertEqual(info1["doc_count"], 3)

        # Second call should reuse cached index
        info2 = ensure_index(self.storage)
        self.assertFalse(info2["rebuilt"])

        # Simulate machine migration: copy only plain-text dirs without .cache/
        migrated_dir = Path(tempfile.mkdtemp(prefix="tk_kb_migrated_"))
        try:
            shutil.copytree(self.tmp / "raw", migrated_dir / "raw")
            shutil.copytree(self.tmp / "meta", migrated_dir / "meta")
            migrated_storage = KBStorage(migrated_dir)
            self.assertFalse(migrated_storage.index_db_path.exists())

            # Querying automatically rebuilds .cache/index.db
            res_cjk = search_docs(migrated_storage, "网络安全")
            self.assertEqual(res_cjk["mode"], "fts5_strict")
            self.assertEqual(res_cjk["total_returned"], 2)

            # Search inside quoted post body
            res_quoted = search_docs(migrated_storage, "疗愈")
            self.assertEqual(res_quoted["total_returned"], 1)
            self.assertEqual(res_quoted["results"][0]["id"], "weibo:2002")

            # Search inside image_desc + ASCII token
            res_img = search_docs(migrated_storage, "CVE_2026_0001 漏斗")
            self.assertEqual(res_img["total_returned"], 1)
            self.assertEqual(res_img["results"][0]["id"], "wechat:abc123")

            # Filters: original-only + date range
            res_filtered = search_docs(migrated_storage, "", date_from="2025-01-01", original_only=True)
            self.assertEqual(res_filtered["total_returned"], 1)
            self.assertEqual(res_filtered["results"][0]["id"], "wechat:abc123")

            # Timeline across years
            tl = timeline_docs(migrated_storage, "网络安全")
            self.assertEqual(tl["years_covered"], 2)
            self.assertEqual([b["year"] for b in tl["timeline"]], ["2020", "2026"])

            # Show by raw ID without prefix
            shown = show_doc(migrated_storage, "abc123")
            self.assertIsNotNone(shown)
            self.assertEqual(shown["title"], "掌控信息，而不是被信息掌控")

            # Stats
            st = get_stats(migrated_storage)
            self.assertEqual(st["total_docs"], 3)
            self.assertEqual(st["tagged_docs"], 2)
        finally:
            shutil.rmtree(migrated_dir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
