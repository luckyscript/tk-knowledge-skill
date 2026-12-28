"""Unit tests for the zero-dependency Quartz v4 content exporter."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from scripts.build_quartz_content import export_quartz_content, linkify_citations


class TestQuartzBuilder(unittest.TestCase):
    def test_linkify_citations_and_adjacent_links(self) -> None:
        sample = (
            "见漏洞定义 [2014-05-14 | weibo:3710085970713869][2016-01-29 | 3936590793516246]\n"
            "长文 [2017-01-17 | wechat:e310d736ca2a4ddc] 和 [2005-05-17 | xfocus:ZRAVFIujot]\n"
            "已链接 [2024-01-01 | weibo:123](https://weibo.com/detail/123) 不重复包裹\n"
            "```\n"
            "代码块内保持原样 [2020-01-01 | weibo:9999999999999999]\n"
            "```\n"
        )
        out, years = linkify_citations(sample)
        self.assertIn("[2014-05-14 | weibo:3710085970713869](https://weibo.com/detail/3710085970713869) ", out)
        self.assertIn("[2016-01-29 | weibo:3936590793516246](https://weibo.com/detail/3936590793516246)", out)
        self.assertIn("[2017-01-17 | wechat:e310d736ca2a4ddc](https://tombkeeper.io/wechat/e310d736ca2a4ddc)", out)
        self.assertIn("[2005-05-17 | xfocus:ZRAVFIujot](https://tombkeeper.io/xfocus/ZRAVFIujot)", out)
        self.assertIn("[2024-01-01 | weibo:123](https://weibo.com/detail/123)", out)
        self.assertNotIn("](https://weibo.com/detail/123](", out)
        self.assertIn("代码块内保持原样 [2020-01-01 | weibo:9999999999999999]", out)
        self.assertEqual(years["2014"], 1)
        self.assertEqual(years["2016"], 1)
        self.assertEqual(years["2017"], 1)
        self.assertEqual(years["2005"], 1)
        self.assertEqual(years["2020"], 0)

    def test_export_quartz_content_structure_and_graph_links(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kb = root / "kb"
            distilled = kb / "distilled"
            (distilled / "topics").mkdir(parents=True)
            (distilled / "archive").mkdir(parents=True)
            (distilled / "daily").mkdir(parents=True)
            (kb / "meta" / "tags").mkdir(parents=True)

            (distilled / "INDEX.md").write_text(
                "# tombkeeper 知识库蒸馏总索引（INDEX）\n\n"
                "- **更新时间**：`2026-12-27T01:00:00+08:00`\n"
                "- **收录规模**：共 `2` 条\n"
                "- **时间跨度**：`2014-05-14` ~ `2026-12-19`\n\n"
                "## 蒸馏专题目录\n\n"
                "- **[网络安全与漏洞研究](topics/security-research.md)**：漏洞是认知差 [2014-05-1\n"
                "- **[AI与大模型](topics/ai-llm.md)**：攻防同源。\n\n"
                "## 历史精华编年史（按年浏览）\n\n"
                "- **[2026 年精华](archive/2026.md)**：共 `1` 条；`1` 条\n"
                "- **[2014 年精华](archive/2014.md)**：共 `1` 条；`1` 条\n",
                encoding="utf-8",
            )
            (distilled / "topics" / "security-research.md").write_text(
                "# 网络安全与漏洞研究\n\n## 专题导览\n\n漏洞是认知差 [2014-05-14 | weibo:3710085970713869][2026-12-16 | weibo:5376745201208353]。\n",
                encoding="utf-8",
            )
            (distilled / "topics" / "ai-llm.md").write_text(
                "# AI与大模型\n\n## 专题导览\n\nAI 攻防同源 [2026-12-16 | weibo:5376745201208353]。\n",
                encoding="utf-8",
            )
            (distilled / "archive" / "2014.md").write_text(
                "# tombkeeper 2014 年精华编年史\n\n"
                "- **年度收录**：共 `1` 条\n"
                "- **精选收录**：`1` 条\n"
                "- **年度高频专题**：网络安全与漏洞研究 (1)\n",
                encoding="utf-8",
            )
            (distilled / "archive" / "2026.md").write_text(
                "# tombkeeper 2026 年精华编年史\n\n"
                "- **年度收录**：共 `1` 条\n"
                "- **精选收录**：`1` 条\n"
                "- **年度高频专题**：AI与大模型 (1) · 网络安全与漏洞研究 (1)\n",
                encoding="utf-8",
            )
            (distilled / "daily" / "2026-12.md").write_text(
                "# 2026-12 每日更新日志\n\n## 2026-12-16\n\n- (AI与大模型, 网络安全与漏洞研究) 新洞察\n",
                encoding="utf-8",
            )
            (kb / "meta" / "tags" / "2026-12.jsonl").write_text(
                json.dumps(
                    {
                        "id": "weibo:5376745201208353",
                        "value_score": 5,
                        "topics": ["AI与大模型", "网络安全与漏洞研究"],
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )

            out = root / "content"
            stats = export_quartz_content(kb, out)
            self.assertEqual(stats["topics"], 2)
            self.assertEqual(stats["archives"], 2)
            self.assertEqual(stats["daily_months"], 1)

            # Verify robots.txt
            self.assertIn("Disallow: /", (out / "robots.txt").read_text(encoding="utf-8"))

            # Verify home index
            home = (out / "index.md").read_text(encoding="utf-8")
            self.assertIn('title: "tombkeeper 二十三年蒸馏知识库"', home)
            self.assertIn("> [!note] 版权声明与致敬", home)
            self.assertIn("tombkeeper.io", home)
            self.assertIn("[[topics/security-research|网络安全与漏洞研究]]", home)
            self.assertNotIn("[2014-05-1", home)  # truncated fragment cleaned
            self.assertIn("[[archive/2026|2026 年精华]]", home)
            self.assertIn("[[daily/2026-12|2026-12 更新日志]]", home)

            # Verify topic page: no duplicate H1, clickable citations, graph footer
            sec = (out / "topics" / "security-research.md").read_text(encoding="utf-8")
            self.assertTrue(sec.startswith("---\ntitle: \"网络安全与漏洞研究\""))
            self.assertNotIn("\n# 网络安全与漏洞研究\n", sec)
            self.assertIn("https://weibo.com/detail/3710085970713869", sec)
            self.assertIn("[[topics/ai-llm|AI与大模型]]", sec)
            self.assertIn("[[archive/2026|2026 年]]", sec)
            self.assertIn("[[archive/2014|2014 年]]", sec)

            # Verify folder landing pages
            self.assertTrue((out / "topics" / "index.md").exists())
            self.assertTrue((out / "archive" / "index.md").exists())
            self.assertTrue((out / "daily" / "index.md").exists())

            # Verify archive nav and topic wikilinks
            arch26 = (out / "archive" / "2026.md").read_text(encoding="utf-8")
            self.assertIn("[[topics/ai-llm|AI与大模型]] (1)", arch26)
            self.assertIn("← [[archive/2014|2014 年]]", arch26)
            self.assertNotIn("\n# tombkeeper 2026 年精华编年史\n", arch26)

            # Verify daily nav
            daily = (out / "daily" / "2026-12.md").read_text(encoding="utf-8")
            self.assertIn("[[archive/2026|2026 年精华编年史]]", daily)
            self.assertIn("[[topics/ai-llm|AI与大模型]]", daily)


if __name__ == "__main__":
    unittest.main()
