"""Comprehensive unit tests for P1 + P2 features:
- Next.js RSC payload full-text & image_desc extraction + Suspense dual-nav pagination
- Resumable monthly Weibo & paged article backfill cursors
- Tier-2 lightweight embeddings + FTS5/Vector RRF hybrid retrieval
- Chronological Map-Reduce hierarchical distillation with Era Digest caching
- KB freshness / staleness checks
"""

from __future__ import annotations

from datetime import datetime, timedelta
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from scripts.adapters.tombkeeper_io import extract_rsc_enrichment, parse_weibo_feed_html
from scripts.backfill import (
    load_backfill_state,
    month_date_bounds,
    prev_month,
    run_article_backfill,
    run_weibo_backfill,
)
from scripts.distill import run_stage2_compile
from scripts.embeddings import LocalVectorStore
from scripts.query import check_freshness, search_docs
from scripts.schema import CST, Document, TagRecord
from scripts.storage import KBStorage


class _MockBackfillAdapter:
    def __init__(self) -> None:
        self.weibo_calls: list[tuple[str, str, bool]] = []
        self.article_calls: list[tuple[str, int, int]] = []

    def fetch_weibo_range(
        self, start_date: str, end_date: str, max_pages: int = 20, original_only: bool = False
    ) -> list[Document]:
        self.weibo_calls.append((start_date, end_date, original_only))
        ym = start_date[:7]
        return [
            Document(
                id=f"weibo:{ym.replace('-', '')}01",
                source="weibo",
                published_at=f"{start_date} 10:00",
                is_original=True,
                body=f"{ym} 原创安全思考",
                url=f"https://tombkeeper.io/weibo/{ym.replace('-', '')}01",
            )
        ]

    def fetch_articles_page_range(
        self,
        section: str = "xfocus",
        start_page: int = 1,
        max_pages: int = 2,
        fetch_full: bool = True,
        existing_full_ids=None,
    ) -> tuple[list[Document], int, bool]:
        self.article_calls.append((section, start_page, max_pages))
        if start_page == 1:
            return (
                [
                    Document(
                        id=f"{section}:p1",
                        source=section,
                        published_at="2005-01-01",
                        title="早期漏洞分析",
                        body="缓冲区溢出原理",
                        url=f"https://tombkeeper.io/{section}/p1",
                    )
                ],
                3,
                True,
            )
        return (
            [
                Document(
                    id=f"{section}:p3",
                    source=section,
                    published_at="2006-06-01",
                    title="安全架构思考",
                    body="纵深防御原则",
                    url=f"https://tombkeeper.io/{section}/p3",
                )
            ],
            4,
            False,
        )


class TestP1P2Features(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="tk_p1p2_test_"))
        self.storage = KBStorage(self.tmp)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_rsc_payload_enrichment_and_suspense_dual_nav(self) -> None:
        img_desc_text = "图一：一张展示纵深防御架构的白板照片，包含多行说明。\n第二行说明。"
        img_desc_bytes = img_desc_text.encode("utf-8")
        full_body = "这是完整未截断的超长原创微博正文，包含完整的底层推理过程与结论。"
        rsc_tree = [
            "$",
            "div",
            None,
            {
                "children": [
                    ["$", "span", None, {"text": full_body, "collapsed": True}],
                    ["$", "$L1a", None, {"weiboId": "999001", "description": "$2a", "model": "gemini-3-flash-preview"}],
                ]
            },
        ]
        rsc_stream = (
            f"2a:T{len(img_desc_bytes):x},{img_desc_text}\n"
            f"b:{json.dumps(rsc_tree, ensure_ascii=False)}\n"
        )
        html = f"""
        <html><body>
        <article class="mt-4"><div class="mt-5"><div class="group bg-white rounded-xl p-5 border">
          <div class="flex items-start justify-between gap-4 mb-3">
            <div class="min-w-0 flex-1">
              <a href="https://weibo.com/u/1401527553">tombkeeper</a>
              <div><span class="whitespace-nowrap">2026-12-07 10:00</span></div>
            </div>
            <div class="inline-flex"><a href="https://weibo.com/detail/999001">orig</a></div>
          </div>
          <div class="text-zinc-800 leading-relaxed"><div>
            <span class="prose">这是被截断的开头...</span><button>展开</button>
          </div></div>
          <div class="mt-3 rounded-xl border border-dashed p-4"><h4>图片描述 by gemini-3-flash-preview</h4></div>
          <div class="mt-4 pt-3 border-t"><a href="/weibo/999001">详情</a></div>
        </div></div></article>
        <nav aria-label="分页导航"><span aria-disabled="true">下一页</span><a href="/?page=2">2</a></nav>
        <nav aria-label="分页导航"><a href="/?page=6810">6810</a><a aria-label="下一页" href="/?page=4">next</a></nav>
        <script>self.__next_f.push([1,{json.dumps(rsc_stream, ensure_ascii=False)}])</script>
        </body></html>
        """

        texts, imgs = extract_rsc_enrichment(html)
        self.assertEqual(texts["999001"], full_body)
        self.assertEqual(imgs["999001"], img_desc_text)

        docs, has_next, max_page = parse_weibo_feed_html(html)
        self.assertTrue(has_next)
        self.assertEqual(max_page, 6810)
        self.assertEqual(len(docs), 1)
        self.assertFalse(docs[0].is_truncated)
        self.assertEqual(docs[0].body, full_body)
        self.assertTrue(docs[0].has_images)
        self.assertEqual(docs[0].image_desc, img_desc_text)

    def test_resumable_backfill_cursors(self) -> None:
        self.assertEqual(prev_month("2026-01"), "2025-12")
        self.assertEqual(month_date_bounds("2024-02"), ("2024-02-01", "2024-02-29"))

        adapter = _MockBackfillAdapter()
        state = load_backfill_state(self.storage)

        # Backfill 2 months: 2025-02 -> 2025-01 and stop
        res1 = run_weibo_backfill(
            self.storage,
            adapter,  # type: ignore[arg-type]
            state,
            months=3,
            start_month="2025-02",
            stop_month="2025-01",
            original_only=True,
        )
        self.assertEqual(len(res1["processed_months"]), 2)
        self.assertTrue(res1["done"])
        self.assertEqual(adapter.weibo_calls[0], ("2025-02-01", "2025-02-28", True))
        self.assertEqual(adapter.weibo_calls[1], ("2025-01-01", "2025-01-31", True))

        # Backfill xfocus across 2 resumable slices
        a1 = run_article_backfill(self.storage, adapter, state, section="xfocus", pages_per_run=2)  # type: ignore[arg-type]
        self.assertFalse(a1["done"])
        self.assertEqual(a1["next_page"], 3)

        a2 = run_article_backfill(self.storage, adapter, state, section="xfocus", pages_per_run=2)  # type: ignore[arg-type]
        self.assertTrue(a2["done"])
        self.assertEqual(len(list(self.storage.iter_documents())), 4)

    def test_tier2_embeddings_and_hybrid_rrf_search(self) -> None:
        self.storage.upsert_documents(
            [
                Document(
                    id="wechat:d1",
                    source="wechat",
                    published_at="2026-01-01",
                    title="个人不可替代性思考",
                    body="深度理解底层原理和跨学科迁移能力是难以被复制的长期优势。",
                    url="https://tombkeeper.io/wechat/d1",
                ),
                Document(
                    id="weibo:d2",
                    source="weibo",
                    published_at="2026-02-01 12:00",
                    body="今天吃了火锅很好吃。",
                    url="https://tombkeeper.io/weibo/d2",
                ),
            ]
        )
        self.storage.upsert_tags(
            [
                TagRecord(id="wechat:d1", value_score=5, topics=["学习方法与个人成长"], takeaway="底层原理构筑长期优势"),
                TagRecord(id="weibo:d2", value_score=1, topics=["其他"], takeaway="日常饮食"),
            ],
            {"wechat:d1": "2026-01", "weibo:d2": "2026-02"},
        )

        # Deterministic mock embedding space: dim0 = career/moat, dim1 = food
        def mock_embed(texts: list[str]) -> list[list[float]]:
            vecs = []
            for t in texts:
                if any(k in t for k in ("原理", "优势", "不可替代", "护城河")):
                    vecs.append([0.99, 0.14])
                else:
                    vecs.append([0.14, 0.99])
            return vecs

        store = LocalVectorStore(self.storage)
        b1 = store.build_incremental(mock_embed, model="mock-emb", dimensions=2, min_score=3)
        self.assertEqual(b1["newly_embedded"], 1)  # only value_score >= 3 embedded
        self.assertEqual(b1["total_indexed"], 1)

        # Second incremental build reuses cached vectors with 0 API calls
        b2 = store.build_incremental(mock_embed, model="mock-emb", dimensions=2, min_score=3)
        self.assertEqual(b2["newly_embedded"], 0)
        self.assertEqual(b2["reused_cached"], 1)

        # Query '护城河' has ZERO lexical overlap with d1, yet Tier-2 RRF recalls d1 cleanly!
        res = search_docs(
            self.storage,
            query="护城河",
            semantic="on",
            embed_query_fn=lambda q: mock_embed([q])[0],
        )
        self.assertTrue(res["semantic_used"])
        self.assertIn("hybrid_rrf", res["mode"])
        self.assertEqual(res["total_returned"], 1)
        self.assertEqual(res["results"][0]["id"], "wechat:d1")

    def test_map_reduce_hierarchical_distillation_and_cache(self) -> None:
        docs = [
            Document(
                id=f"weibo:mr{i}",
                source="weibo",
                published_at=f"20{18 + i}-06-01 10:00",
                body=f"第 {i} 年关于网络安全与漏洞研究的深度思考。",
                url=f"https://tombkeeper.io/weibo/mr{i}",
            )
            for i in range(7)
        ]
        self.storage.upsert_documents(docs)
        self.storage.upsert_tags(
            [
                TagRecord(id=d.id, value_score=5, topics=["网络安全与漏洞研究"], takeaway=f"第{i}年思考")
                for i, d in enumerate(docs)
            ],
            {d.id: d.year_month for d in docs},
        )

        call_log: list[tuple[str, str]] = []

        def mock_llm(sys_p: str, usr_p: str, model: str) -> str:
            if "专题分期整理编辑" in sys_p:
                call_log.append(("map", model))
                return "### 阶段摘要\n- 关键观点 [2020-06-01 | weibo:mr2]"
            call_log.append(("reduce", model))
            return "# 网络安全与漏洞研究\n\n## 专题导览\n跨年代汇总。\n\n## 观点演进时间线\n- 2018-2024 演进 [2020-06-01 | weibo:mr2]"

        # First compile: 7 docs with threshold=4, chunk_size=3 -> 3 Map calls (fast) + 1 Reduce call (strong)
        r1 = run_stage2_compile(
            self.storage,
            llm_fn=mock_llm,
            model="strong-model",
            map_model="fast-model",
            map_reduce_threshold=4,
            chunk_size=3,
        )
        self.assertEqual(r1["topics_matched"]["网络安全与漏洞研究"]["strategy"], "map_reduce")
        self.assertEqual([c[0] for c in call_log], ["map", "map", "map", "reduce"])
        self.assertEqual(call_log[0][1], "fast-model")
        self.assertEqual(call_log[-1][1], "strong-model")

        # Second compile with unchanged docs: 0 Map calls (all 3 Era Digests cached!), only 1 Reduce call
        call_log.clear()
        run_stage2_compile(
            self.storage,
            llm_fn=mock_llm,
            model="strong-model",
            map_model="fast-model",
            map_reduce_threshold=4,
            chunk_size=3,
        )
        self.assertEqual([c[0] for c in call_log], ["reduce"])

    def test_freshness_staleness_check(self) -> None:
        self.storage.ensure_dirs()
        # Fresh timestamp (1h ago)
        self.storage.sync_state_path.write_text(
            json.dumps({"updated_at": (datetime.now(CST) - timedelta(hours=1)).isoformat()}),
            encoding="utf-8",
        )
        f1 = check_freshness(self.storage, stale_hours=24.0)
        self.assertFalse(f1["is_stale"])

        # Stale timestamp (48h ago)
        self.storage.sync_state_path.write_text(
            json.dumps({"updated_at": (datetime.now(CST) - timedelta(hours=48)).isoformat()}),
            encoding="utf-8",
        )
        f2 = check_freshness(self.storage, stale_hours=24.0)
        self.assertTrue(f2["is_stale"])
        self.assertGreaterEqual(f2["hours_since_sync"], 47.0)


if __name__ == "__main__":
    unittest.main()
