"""Unit tests for the dual-mode MCP server service layer and Bearer auth."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from scripts.distill import generate_yearly_archives, refresh_index_md
from scripts.indexer import ensure_index
from scripts.mcp_server import TKKnowledgeService, verify_bearer_token
from scripts.schema import Document, TagRecord
from scripts.storage import KBStorage


class TestMCPServer(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.kb_dir = Path(self._tmp.name) / "kb"
        self.storage = KBStorage(self.kb_dir)
        self.storage.ensure_dirs()

        docs = [
            Document(
                id="weibo:3684773652218843",
                source="weibo",
                published_at="2014-03-05 14:46",
                body="入侵成本与匿名收益的套利空间是比特币最大问题。",
                url="https://weibo.com/detail/3684773652218843",
                source_url="https://weibo.com/detail/3684773652218843",
                is_original=True,
                retweet_by_tk_count=5,
            ),
            Document(
                id="wechat:1Yx2n7NpIgz",
                source="wechat",
                published_at="2026-03-08",
                title="掌控信息，而不是被信息掌控",
                body="在信息过载时代，过滤信息比获取信息更重要。",
                url="https://tombkeeper.io/wechat/1Yx2n7NpIgz",
                source_url="https://mp.weixin.qq.com/s/test",
                is_original=True,
            ),
        ]
        self.storage.upsert_documents(docs)
        self.storage.upsert_tags(
            [
                TagRecord(
                    id="weibo:3684773652218843",
                    value_score=5,
                    topics=["网络安全与漏洞研究", "经济商业与投资"],
                    entities=["比特币"],
                    takeaway="入侵成本与匿名收益差构成比特币生态安全风险。",
                ),
                TagRecord(
                    id="wechat:1Yx2n7NpIgz",
                    value_score=5,
                    topics=["信息管理与阅读"],
                    entities=[],
                    takeaway="训练默认不接收与主动过滤能力。",
                ),
            ],
            {"weibo:3684773652218843": "2014-03", "wechat:1Yx2n7NpIgz": "2026-03"},
        )
        (self.storage.topics_dir / "security-research.md").write_text(
            "# 网络安全与漏洞研究\n\n## 专题导览\n\n漏洞是认知差。\n",
            encoding="utf-8",
        )
        generate_yearly_archives(self.storage, min_score=4)
        refresh_index_md(self.storage)
        ensure_index(self.storage)
        self.service = TKKnowledgeService(self.kb_dir)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_bearer_token_verification(self) -> None:
        self.assertTrue(verify_bearer_token("Bearer secret-1", ["secret-1", "secret-2"]))
        self.assertTrue(verify_bearer_token("bearer secret-2", ["secret-1", "secret-2"]))
        self.assertFalse(verify_bearer_token("Bearer wrong", ["secret-1"]))
        self.assertFalse(verify_bearer_token("Basic secret-1", ["secret-1"]))
        self.assertFalse(verify_bearer_token("", ["secret-1"]))
        self.assertFalse(verify_bearer_token("Bearer secret-1", []))

    def test_service_search_timeline_get_doc_and_stats(self) -> None:
        res = self.service.search("比特币", year="2014", limit=5)
        self.assertEqual(res["total_returned"], 1)
        self.assertEqual(res["results"][0]["url"], "https://weibo.com/detail/3684773652218843")

        tl = self.service.timeline("比特币")
        self.assertEqual(tl["years_covered"], 1)
        self.assertEqual(tl["timeline"][0]["year"], "2014")

        got = self.service.get_doc("3684773652218843")
        self.assertTrue(got["found"])
        self.assertEqual(got["document"]["id"], "weibo:3684773652218843")

        missing = self.service.get_doc("weibo:nonexistent")
        self.assertFalse(missing["found"])

        st = self.service.stats()
        self.assertEqual(st["total_docs"], 2)
        self.assertEqual(st["yearly_archive_years"], ["2014", "2026"])

    def test_service_read_index_topic_and_archive(self) -> None:
        self.assertIn("INDEX", self.service.read_index())
        self.assertIn("漏洞是认知差", self.service.read_topic("security-research"))
        self.assertIn("漏洞是认知差", self.service.read_topic("网络安全与漏洞研究"))
        self.assertIn("漏洞是认知差", self.service.read_topic("网络安全"))
        self.assertIn("security-research", self.service.read_topic("list"))
        self.assertIn("2014 年精华编年史", self.service.read_archive("2014"))
        self.assertIn("2014", self.service.read_archive("list"))
        self.assertIn("Invalid year", self.service.read_archive("../etc/passwd"))

    def test_service_refresh_without_git(self) -> None:
        res = self.service.refresh(git_pull=False)
        self.assertTrue(res["ok"])
        self.assertEqual(res["total_docs"], 2)


if __name__ == "__main__":
    unittest.main()
