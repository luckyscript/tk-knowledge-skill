#!/usr/bin/env python3
"""Daily incremental sync and offline import CLI for tk-knowledge-skill.

Examples:
  # Daily incremental sync (last 2 days of Weibo + page 1 of WeChat articles)
  python3 scripts/sync_daily.py --days 2

  # Initial MVP bootstrap (last 30 days of Weibo + up to 15 WeChat articles)
  python3 scripts/sync_daily.py --days 30 --max-weibo-pages 40 --articles wechat --article-pages 3

  # Import offline JSONL/JSON dump (e.g. maintainer export or third-party backup)
  python3 scripts/sync_daily.py --import-file ./historical_dump.jsonl
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta
import json
from pathlib import Path
import sys
from typing import Optional

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.adapters.tombkeeper_io import TombkeeperIOAdapter
from scripts.indexer import ensure_index
from scripts.schema import CST, Document, resolve_kb_dir
from scripts.storage import KBStorage


def import_offline_file(path: Path) -> list[Document]:
    """Import normalized Document records from a JSONL or JSON array file."""
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return []
    docs: list[Document] = []
    if raw.startswith("["):
        items = json.loads(raw)
        for obj in items:
            docs.append(Document.from_dict(obj))
    else:
        for line in raw.splitlines():
            line = line.strip()
            if line:
                docs.append(Document.from_dict(json.loads(line)))
    return docs


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Daily incremental sync for tombkeeper knowledge base.")
    parser.add_argument("--kb-dir", help="Knowledge base directory (default: $TK_KB_DIR or ./kb or ~/.tk-kb)")
    parser.add_argument("--days", type=int, default=2, help="Number of trailing days of Weibo to sync (default: 2)")
    parser.add_argument("--start-date", help="Explicit Weibo start date YYYY-MM-DD (overrides --days)")
    parser.add_argument("--end-date", help="Explicit Weibo end date YYYY-MM-DD (default: today CST)")
    parser.add_argument("--max-weibo-pages", type=int, default=10, help="Max Weibo pages to fetch (5 posts/page)")
    parser.add_argument("--original-only", action="store_true", help="Only fetch original Weibo posts (isOriginal=true)")
    parser.add_argument("--skip-weibo", action="store_true", help="Skip Weibo feed sync")
    parser.add_argument(
        "--articles",
        nargs="*",
        choices=["wechat", "baidu", "xfocus"],
        default=["wechat"],
        help="Article sections to sync (default: wechat)",
    )
    parser.add_argument("--article-pages", type=int, default=1, help="Pages per article section (5 articles/page)")
    parser.add_argument("--article-limit", type=int, default=None, help="Max articles per section to fetch")
    parser.add_argument("--skip-articles", action="store_true", help="Skip long-form article sync")
    parser.add_argument("--min-delay", type=float, default=1.5, help="Polite minimum delay between HTTP requests (sec)")
    parser.add_argument("--max-delay", type=float, default=2.5, help="Polite maximum delay between HTTP requests (sec)")
    parser.add_argument("--import-file", help="Import offline JSON/JSONL document dump instead of HTTP sync")
    parser.add_argument("--no-rebuild-index", action="store_true", help="Skip rebuilding local .cache/index.db")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    storage = KBStorage(resolve_kb_dir(args.kb_dir))
    storage.ensure_dirs()

    fetched_docs: list[Document] = []
    state = storage.load_sync_state()

    if args.import_file:
        import_path = Path(args.import_file).expanduser().resolve()
        fetched_docs = import_offline_file(import_path)
        print(f"Loaded {len(fetched_docs)} documents from {import_path}")
    else:
        adapter = TombkeeperIOAdapter(min_delay=args.min_delay, max_delay=args.max_delay)
        today = datetime.now(CST).date()
        end_date = args.end_date or today.isoformat()
        start_date = args.start_date or (today - timedelta(days=max(0, args.days - 1))).isoformat()

        if not args.skip_weibo:
            print(
                f"[sync] Fetching Weibo posts from {start_date} to {end_date} "
                f"(max {args.max_weibo_pages} pages, original_only={args.original_only})...",
                flush=True,
            )
            weibo_docs = adapter.fetch_weibo_range(
                start_date=start_date,
                end_date=end_date,
                max_pages=args.max_weibo_pages,
                original_only=args.original_only,
            )
            print(f"[sync] Fetched {len(weibo_docs)} Weibo posts.", flush=True)
            fetched_docs.extend(weibo_docs)
            state["last_weibo_range"] = {"start_date": start_date, "end_date": end_date, "count": len(weibo_docs)}

        if not args.skip_articles and args.articles:
            existing_full_ids = {
                d.id for d in storage.iter_documents() if d.source != "weibo" and not d.is_truncated
            }
            for section in args.articles:
                print(f"[sync] Fetching /{section} articles (max {args.article_pages} pages, limit={args.article_limit})...", flush=True)
                art_docs = adapter.fetch_articles(
                    section=section,
                    max_pages=args.article_pages,
                    fetch_full=True,
                    limit=args.article_limit,
                    existing_full_ids=existing_full_ids,
                )
                print(f"[sync] Fetched {len(art_docs)} new /{section} articles.", flush=True)
                fetched_docs.extend(art_docs)
                state.setdefault("last_articles", {})[section] = len(art_docs)

    upsert_stats = storage.upsert_documents(fetched_docs)
    state["last_upsert"] = upsert_stats
    storage.save_sync_state(state)
    print(f"[sync] Upsert complete: {upsert_stats}")

    if not args.no_rebuild_index:
        idx_info = ensure_index(storage)
        print(f"[index] {idx_info}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
