#!/usr/bin/env python3
"""Cross-agent CLI for querying the tombkeeper plain-text + FTS5 knowledge base.

Zero external dependencies (Python 3.10+ stdlib only). Automatically builds/heals
the disposable local .cache/index.db whenever source files change.
"""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from typing import Any, Optional

# Support running both as `python3 scripts/query.py` and `python3 -m scripts.query`
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.embeddings import LocalVectorStore, StdlibEmbeddingClient
from scripts.indexer import (
    build_fts_query,
    build_relaxed_fts_query,
    ensure_index,
    open_readonly_db,
)
from scripts.schema import CST, resolve_kb_dir
from scripts.storage import KBStorage


def check_freshness(storage: KBStorage, stale_hours: Optional[float] = None) -> dict[str, Any]:
    """Check whether the local KB has gone stale compared to sync_state.json updated_at."""
    if stale_hours is None:
        env_val = os.environ.get("TK_STALE_HOURS", "").strip()
        try:
            stale_hours = float(env_val) if env_val else 24.0
        except ValueError:
            stale_hours = 24.0

    state = storage.load_sync_state()
    updated_str = state.get("updated_at")
    if not updated_str:
        return {
            "is_stale": True,
            "hours_since_sync": None,
            "last_synced_at": None,
            "stale_threshold_hours": stale_hours,
        }

    try:
        last_dt = datetime.fromisoformat(updated_str)
        if last_dt.tzinfo is None:
            last_dt = last_dt.replace(tzinfo=CST)
        delta_hours = round((datetime.now(CST) - last_dt).total_seconds() / 3600.0, 1)
        return {
            "is_stale": delta_hours > stale_hours,
            "hours_since_sync": max(0.0, delta_hours),
            "last_synced_at": updated_str,
            "stale_threshold_hours": stale_hours,
        }
    except ValueError:
        return {
            "is_stale": True,
            "hours_since_sync": None,
            "last_synced_at": updated_str,
            "stale_threshold_hours": stale_hours,
        }


def try_auto_pull(storage: KBStorage) -> dict[str, Any]:
    """Best-effort git pull --ff-only when KB is stale; never raises on offline networks."""
    fresh = check_freshness(storage)
    if not fresh["is_stale"]:
        return {"attempted": False, "reason": "fresh"}
    git_cwd = storage.root if (storage.root / ".git").exists() else storage.root.parent
    if not (git_cwd / ".git").exists():
        return {"attempted": False, "reason": "not_a_git_repo"}
    try:
        proc = subprocess.run(
            ["git", "-C", str(git_cwd), "pull", "--ff-only"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if proc.returncode == 0:
            ensure_index(storage)
            return {"attempted": True, "ok": True, "output": proc.stdout.strip()}
        return {"attempted": True, "ok": False, "error": (proc.stderr or proc.stdout).strip()}
    except Exception as exc:
        return {"attempted": True, "ok": False, "error": str(exc)}


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["is_original"] = bool(d.get("is_original", 1))
    d["has_images"] = bool(d.get("has_images", 0))
    d["is_truncated"] = bool(d.get("is_truncated", 0))
    d["topics"] = json.loads(d.pop("topics_json", "[]") or "[]")
    d["entities"] = json.loads(d.pop("entities_json", "[]") or "[]")
    return d


def _compute_boost(row: dict[str, Any]) -> float:
    """Quality/authority boost combining source type, value_score, and TK self-retweets."""
    boost = 1.0
    if row["source"] != "weibo":
        boost += 0.35
    if row["is_original"]:
        boost += 0.15
    score = int(row.get("value_score") or 0)
    if score >= 4:
        boost += 0.30
    elif score == 3:
        boost += 0.10
    elif score == 1:
        boost -= 0.25
    rt = max(int(row.get("retweet_by_tk_count") or 0), int(row.get("quoted_retweet_by_tk_count") or 0))
    if rt > 0:
        boost += min(0.40, 0.10 * rt)
    return max(0.3, boost)


def search_docs(
    storage: KBStorage,
    query: str,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    source: str = "all",
    original_only: bool = False,
    min_score: int = 0,
    topic: Optional[str] = None,
    limit: int = 10,
    semantic: str = "auto",
    embed_query_fn: Optional[Any] = None,
) -> dict[str, Any]:
    conn = open_readonly_db(storage)
    try:
        where_clauses: list[str] = []
        params: list[Any] = []

        if date_from:
            where_clauses.append("d.date_str >= ?")
            params.append(date_from)
        if date_to:
            where_clauses.append("d.date_str <= ?")
            params.append(date_to)
        if source and source != "all":
            where_clauses.append("d.source = ?")
            params.append(source)
        if original_only:
            where_clauses.append("d.is_original = 1")
        if min_score > 0:
            where_clauses.append("d.value_score >= ?")
            params.append(min_score)
        if topic:
            where_clauses.append("d.topics_json LIKE ?")
            params.append(f"%{topic}%")

        where_sql = (" AND " + " AND ".join(where_clauses)) if where_clauses else ""
        mode = "filter_only"
        rows: list[sqlite3.Row] = []
        pool_limit = max(limit * 4, 40)

        if query.strip():
            fts_expr = build_fts_query(query, operator="AND")
            mode = "fts5_strict"
            sql = f"""
                SELECT d.*, bm25(docs_fts, 3.0, 2.0, 1.2, 1.0, 1.8) AS bm25_score
                FROM docs_fts
                JOIN docs d ON d.rowid = docs_fts.rowid
                WHERE docs_fts MATCH ? {where_sql}
                ORDER BY bm25_score ASC
                LIMIT ?
            """
            if fts_expr:
                rows = conn.execute(sql, [fts_expr, *params, pool_limit]).fetchall()

            if not rows:
                relaxed_expr = build_relaxed_fts_query(query)
                if relaxed_expr and relaxed_expr != fts_expr:
                    mode = "fts5_relaxed"
                    rows = conn.execute(sql, [relaxed_expr, *params, pool_limit]).fetchall()
        else:
            sql = f"""
                SELECT d.*, 0.0 AS bm25_score
                FROM docs d
                WHERE 1=1 {where_sql}
                ORDER BY d.published_at DESC
                LIMIT ?
            """
            rows = conn.execute(sql, [*params, limit]).fetchall()

        # Optional Tier-2 semantic vector retrieval + Reciprocal Rank Fusion (RRF)
        vec_store = LocalVectorStore(storage)
        vec_available = vec_store.exists()
        vec_ranks: dict[str, tuple[int, float]] = {}
        semantic_used = False

        if query.strip() and semantic != "off" and vec_available:
            q_vec: Optional[list[float]] = None
            if embed_query_fn is not None:
                q_vec = embed_query_fn(query)
            else:
                embed_client = StdlibEmbeddingClient()
                if embed_client.is_configured():
                    try:
                        vecs = embed_client.embed_texts([query])
                        q_vec = vecs[0] if vecs else None
                    except Exception:
                        if semantic == "on":
                            raise
            if q_vec:
                semantic_used = True
                for rank_idx, (doc_id, sim) in enumerate(vec_store.search(q_vec, top_k=pool_limit), 1):
                    vec_ranks[doc_id] = (rank_idx, sim)

        if semantic_used:
            mode = f"hybrid_rrf({mode}+vec)"
            fts_by_id: dict[str, tuple[int, dict[str, Any]]] = {}
            for r_idx, r in enumerate(rows, 1):
                item = _row_to_dict(r)
                item.pop("bm25_score", None)
                fts_by_id[item["id"]] = (r_idx, item)

            # Fetch metadata for vector-only candidates that also satisfy SQL filters
            missing_ids = [did for did in vec_ranks if did not in fts_by_id]
            vec_only_items: dict[str, dict[str, Any]] = {}
            if missing_ids:
                placeholders = ",".join("?" for _ in missing_ids)
                v_sql = f"SELECT d.* FROM docs d WHERE d.id IN ({placeholders}) {where_sql}"
                for r in conn.execute(v_sql, [*missing_ids, *params]).fetchall():
                    item = _row_to_dict(r)
                    vec_only_items[item["id"]] = item

            candidate_ids = set(fts_by_id.keys()) | set(vec_only_items.keys())
            results = []
            rrf_k = 60.0
            for cid in candidate_ids:
                item = fts_by_id[cid][1] if cid in fts_by_id else vec_only_items[cid]
                score = 0.0
                if cid in fts_by_id:
                    score += 1.0 / (rrf_k + fts_by_id[cid][0])
                if cid in vec_ranks:
                    score += 1.0 / (rrf_k + vec_ranks[cid][0])
                    item["semantic_sim"] = round(vec_ranks[cid][1], 4)
                item["rank_score"] = round(score * _compute_boost(item), 6)
                results.append(item)
            results.sort(key=lambda x: (x["rank_score"], x["published_at"]), reverse=True)
            results = results[:limit]
        else:
            results = []
            for idx, r in enumerate(rows):
                item = _row_to_dict(r)
                bm25 = float(item.pop("bm25_score", 0.0))
                # SQLite bm25() returns negative scores where more negative = better match
                relevance = -bm25 if bm25 < 0 else (1.0 / (idx + 1))
                item["rank_score"] = round(relevance * _compute_boost(item), 4)
                results.append(item)

            if query.strip():
                results.sort(key=lambda x: (x["rank_score"], x["published_at"]), reverse=True)
            results = results[:limit]

        return {
            "query": query,
            "mode": mode,
            "semantic_cache_available": vec_available,
            "semantic_used": semantic_used,
            "freshness": check_freshness(storage),
            "total_returned": len(results),
            "results": results,
        }
    finally:
        conn.close()


def timeline_docs(
    storage: KBStorage,
    query: str,
    topic: Optional[str] = None,
    per_year: int = 3,
    min_score: int = 0,
) -> dict[str, Any]:
    """Group top matching historical posts by year to trace viewpoint evolution."""
    search_res = search_docs(
        storage=storage,
        query=query,
        topic=topic,
        min_score=min_score,
        limit=200,
    )
    by_year: dict[str, list[dict[str, Any]]] = {}
    for item in search_res["results"]:
        by_year.setdefault(item["year"], []).append(item)

    timeline: list[dict[str, Any]] = []
    for year in sorted(by_year.keys()):
        picks = sorted(by_year[year], key=lambda x: (x["rank_score"], x["published_at"]), reverse=True)[:per_year]
        timeline.append({"year": year, "count_matched": len(by_year[year]), "highlights": picks})

    return {
        "query": query,
        "topic": topic,
        "years_covered": len(timeline),
        "timeline": timeline,
    }


def show_doc(storage: KBStorage, doc_id: str) -> Optional[dict[str, Any]]:
    conn = open_readonly_db(storage)
    try:
        row = conn.execute("SELECT * FROM docs WHERE id = ?", (doc_id,)).fetchone()
        if row is None and ":" not in doc_id:
            row = conn.execute("SELECT * FROM docs WHERE id LIKE ?", (f"%:{doc_id}",)).fetchone()
        return _row_to_dict(row) if row else None
    finally:
        conn.close()


def get_stats(storage: KBStorage) -> dict[str, Any]:
    idx_info = ensure_index(storage)
    conn = open_readonly_db(storage)
    try:
        total = conn.execute("SELECT COUNT(*) FROM docs").fetchone()[0]
        tagged = conn.execute("SELECT COUNT(*) FROM docs WHERE value_score > 0").fetchone()[0]
        by_source = dict(
            conn.execute("SELECT source, COUNT(*) FROM docs GROUP BY source ORDER BY COUNT(*) DESC").fetchall()
        )
        date_range = conn.execute("SELECT MIN(published_at), MAX(published_at) FROM docs").fetchone()
        topic_counts: dict[str, int] = {}
        for (t_json,) in conn.execute("SELECT topics_json FROM docs WHERE topics_json != '[]'").fetchall():
            for t in json.loads(t_json):
                topic_counts[t] = topic_counts.get(t, 0) + 1
        top_topics = sorted(topic_counts.items(), key=lambda kv: kv[1], reverse=True)[:20]
    finally:
        conn.close()

    distilled_topics = (
        sorted(p.name for p in storage.topics_dir.glob("*.md")) if storage.topics_dir.exists() else []
    )
    return {
        "kb_dir": str(storage.root),
        "index_rebuilt": idx_info["rebuilt"],
        "total_docs": total,
        "tagged_docs": tagged,
        "by_source": by_source,
        "earliest_published_at": date_range[0] if date_range else None,
        "latest_published_at": date_range[1] if date_range else None,
        "top_topics": top_topics,
        "distilled_topic_files": distilled_topics,
        "semantic_cache_available": LocalVectorStore(storage).exists(),
        "freshness": check_freshness(storage),
        "sync_state": storage.load_sync_state(),
    }


def _truncate(text: str, max_len: int = 260) -> str:
    clean = " ".join(text.split())
    return clean if len(clean) <= max_len else clean[:max_len].rstrip() + "..."


def _print_search_md(payload: dict[str, Any]) -> None:
    fresh = payload.get("freshness") or {}
    if fresh.get("is_stale") and fresh.get("hours_since_sync") is not None:
        print(
            f"> 提示：本地知识库距上次同步已过去 {fresh['hours_since_sync']} 小时，"
            "可运行 `python3 scripts/query.py pull` 获取最新云端更新。\n"
        )
    print(f"### 检索结果：`{payload['query']}`（模式：{payload['mode']}，命中 {payload['total_returned']} 条）\n")
    if not payload["results"]:
        print("_未找到匹配记录。可尝试拆短关键词、放宽日期筛选，或先查阅 `distilled/INDEX.md`。_")
        return
    for i, item in enumerate(payload["results"], 1):
        title_part = f" **{item['title']}**" if item.get("title") else ""
        tags = []
        tags.append(item["source"])
        if item["is_original"]:
            tags.append("原创")
        else:
            tags.append("转发")
        if item.get("value_score"):
            tags.append(f"价值:{item['value_score']}/5")
        rt = max(item.get("retweet_by_tk_count", 0), item.get("quoted_retweet_by_tk_count", 0))
        if rt:
            tags.append(f"TK转发{rt}次")
        print(f"{i}. **[{item['published_at']}]**{title_part} (`{item['id']}` | {', '.join(tags)})")
        if item.get("takeaway"):
            print(f"   - 提炼：{item['takeaway']}")
        print(f"   - 正文：{_truncate(item['body'], 280)}")
        if item.get("quoted_body"):
            q_who = item.get("quoted_author") or "原博"
            print(f"   - 原博（{q_who}）：{_truncate(item['quoted_body'], 180)}")
        if item.get("image_desc"):
            print(f"   - 配图描述：{_truncate(item['image_desc'], 160)}")
        print(f"   - 链接：{item['url']}\n")


def _print_timeline_md(payload: dict[str, Any]) -> None:
    label = payload["query"] or payload.get("topic") or "全部"
    print(f"### 观点演进时间线：`{label}`（跨 {payload['years_covered']} 个年份）\n")
    for bucket in payload["timeline"]:
        print(f"#### {bucket['year']} 年（匹配 {bucket['count_matched']} 条）")
        for item in bucket["highlights"]:
            summary = item.get("takeaway") or _truncate(item["body"], 180)
            print(f"- **[{item['date_str']}]** (`{item['id']}`) {summary} — {item['url']}")
        print()


def _print_show_md(item: dict[str, Any]) -> None:
    if item.get("title"):
        print(f"# {item['title']}\n")
    print(f"- **ID**: `{item['id']}`")
    print(f"- **来源**: `{item['source']}` | **时间**: `{item['published_at']}` | **原创**: `{item['is_original']}`")
    if item.get("value_score"):
        print(f"- **信息密度**: {item['value_score']}/5 | **主题**: {', '.join(item.get('topics', []))}")
    if item.get("takeaway"):
        print(f"- **核心提炼**: {item['takeaway']}")
    print(f"- **站内链接**: {item['url']}")
    if item.get("source_url"):
        print(f"- **原始链接**: {item['source_url']}")
    print("\n## 正文\n")
    print(item["body"])
    if item.get("quoted_body"):
        print(f"\n## 被转发原博（{item.get('quoted_author') or '未知'} {item.get('quoted_at') or ''}）\n")
        print(item["quoted_body"])
    if item.get("image_desc"):
        print("\n## 配图描述\n")
        print(item["image_desc"])


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Query the tombkeeper plain-text AI knowledge base.")
    parser.add_argument("--kb-dir", default=None, help="Knowledge base directory (default: $TK_KB_DIR or ./kb or ~/.tk-kb)")
    parser.add_argument("--json", action="store_true", default=False, help="Output structured JSON")
    parser.add_argument(
        "--auto-pull",
        action="store_true",
        default=False,
        help="Automatically run git pull --ff-only before querying if KB is stale (or set TK_AUTO_PULL=1)",
    )

    # Allow passing --kb-dir, --json, and --auto-pull either before OR after the subcommand
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--kb-dir", default=argparse.SUPPRESS, help="Knowledge base directory")
    shared.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")
    shared.add_argument("--auto-pull", action="store_true", default=argparse.SUPPRESS, help="Auto pull when stale")

    sub = parser.add_subparsers(dest="command", required=True)

    p_search = sub.add_parser("search", parents=[shared], help="Hybrid full-text search over archived posts and articles")
    p_search.add_argument("query", nargs="?", default="", help="Search keywords (optional if filtering)")
    p_search.add_argument("--from", dest="date_from", help="Start date YYYY-MM-DD")
    p_search.add_argument("--to", dest="date_to", help="End date YYYY-MM-DD")
    p_search.add_argument("--source", choices=["all", "weibo", "wechat", "baidu", "xfocus"], default="all")
    p_search.add_argument("--original-only", action="store_true", help="Only return original posts")
    p_search.add_argument("--min-score", type=int, default=0, help="Minimum distilled value_score (1-5)")
    p_search.add_argument("--topic", help="Filter by distilled topic name")
    p_search.add_argument("--limit", type=int, default=10, help="Max results to return")
    p_search.add_argument(
        "--semantic",
        choices=["auto", "on", "off"],
        default="auto",
        help="Tier-2 vector + FTS5 RRF hybrid mode (default: auto when vector cache & key exist)",
    )

    p_tl = sub.add_parser("timeline", parents=[shared], help="Show year-by-year historical highlights for a keyword/topic")
    p_tl.add_argument("query", nargs="?", default="", help="Search keywords")
    p_tl.add_argument("--topic", help="Filter by distilled topic name")
    p_tl.add_argument("--per-year", type=int, default=3, help="Max highlights per year")
    p_tl.add_argument("--min-score", type=int, default=0)

    p_show = sub.add_parser("show", parents=[shared], help="Show complete context of a single document by ID")
    p_show.add_argument("id", help="Document ID (e.g. weibo:5373158047613798 or raw numeric/slug ID)")

    sub.add_parser("stats", parents=[shared], help="Show KB coverage, sync status, and distilled topics")

    p_rebuild = sub.add_parser("rebuild", parents=[shared], help="Force rebuild the disposable local .cache/index.db")
    p_rebuild.add_argument("--force", action="store_true", default=True)

    sub.add_parser(
        "pull",
        parents=[shared],
        help="Run git pull --ff-only on the KB repo and refresh local .cache/index.db",
    )

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    storage = KBStorage(resolve_kb_dir(args.kb_dir))

    auto_pull = bool(args.auto_pull) or os.environ.get("TK_AUTO_PULL", "").strip().lower() in ("1", "true", "yes")
    if auto_pull and args.command in ("search", "timeline", "show", "stats"):
        try_auto_pull(storage)

    if args.command == "rebuild":
        info = ensure_index(storage, force=True)
        if args.json:
            print(json.dumps(info, ensure_ascii=False, indent=2))
        else:
            print(f"Index rebuilt: {info['doc_count']} docs in {info.get('elapsed_ms', 0)} ms -> {info['db_path']}")
        return 0

    if args.command == "pull":
        # Find git root (either KB dir itself or its parent repo)
        git_cwd = storage.root if (storage.root / ".git").exists() else storage.root.parent
        proc = subprocess.run(
            ["git", "-C", str(git_cwd), "pull", "--ff-only"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            print(f"git pull failed in {git_cwd}:\n{proc.stderr.strip() or proc.stdout.strip()}", file=sys.stderr)
            return proc.returncode
        idx_info = ensure_index(storage)
        payload = {
            "git_dir": str(git_cwd),
            "git_output": proc.stdout.strip(),
            "index": idx_info,
        }
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"[git] {payload['git_output']}")
            print(f"[index] rebuilt={idx_info['rebuilt']}, docs={idx_info['doc_count']}")
        return 0

    if args.command == "stats":
        stats = get_stats(storage)
        if args.json:
            print(json.dumps(stats, ensure_ascii=False, indent=2))
        else:
            print(f"KB 目录: {stats['kb_dir']}")
            print(f"文档总数: {stats['total_docs']}（已打标: {stats['tagged_docs']}）")
            print(f"来源分布: {stats['by_source']}")
            print(f"时间跨度: {stats['earliest_published_at']} ~ {stats['latest_published_at']}")
            print(f"蒸馏专题: {len(stats['distilled_topic_files'])} 份 -> {', '.join(stats['distilled_topic_files']) or '暂无'}")
            print(f"语义向量缓存: {'已就绪' if stats['semantic_cache_available'] else '未构建（纯 FTS5 模式）'}")
            fresh = stats["freshness"]
            if fresh.get("last_synced_at"):
                status_txt = f"已过期（{fresh['hours_since_sync']}h 前）" if fresh["is_stale"] else f"新鲜（{fresh['hours_since_sync']}h 前）"
                print(f"同步新鲜度: {status_txt}，上次同步 {fresh['last_synced_at']}")
        return 0

    if args.command == "search":
        payload = search_docs(
            storage=storage,
            query=args.query,
            date_from=args.date_from,
            date_to=args.date_to,
            source=args.source,
            original_only=args.original_only,
            min_score=args.min_score,
            topic=args.topic,
            limit=args.limit,
            semantic=args.semantic,
        )
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            _print_search_md(payload)
        return 0

    if args.command == "timeline":
        payload = timeline_docs(
            storage=storage,
            query=args.query,
            topic=args.topic,
            per_year=args.per_year,
            min_score=args.min_score,
        )
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            _print_timeline_md(payload)
        return 0

    if args.command == "show":
        item = show_doc(storage, args.id)
        if not item:
            print(f"Document not found: {args.id}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(item, ensure_ascii=False, indent=2))
        else:
            _print_show_md(item)
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
