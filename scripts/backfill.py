#!/usr/bin/env python3
"""Resumable historical backfill CLI for tombkeeper.io (Weibo monthly cursor + Baidu/XFocus/WeChat).

Persists cursor state in kb/meta/backfill_state.json so large historical archives can be
fetched politely across multiple GitHub Actions or local runs without timeouts or duplicates.

Examples:
  # Backfill 1 month of original Weibo posts stepping backward from cursor (default stop: 2025-01)
  python3 scripts/backfill.py --target weibo --months 1 --original-only

  # Backfill XFocus (73 articles, 15 pages) in resumable chunks of 15 pages
  python3 scripts/backfill.py --target xfocus --pages-per-run 15

  # Backfill Baidu Space (164 articles, 33 pages) in resumable chunks of 12 pages
  python3 scripts/backfill.py --target baidu --pages-per-run 12
"""

from __future__ import annotations

import argparse
import calendar
from datetime import datetime
import json
from pathlib import Path
import sys
from typing import Any, Optional

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.adapters.tombkeeper_io import TombkeeperIOAdapter
from scripts.indexer import ensure_index
from scripts.schema import CST, now_iso, resolve_kb_dir
from scripts.storage import KBStorage

EARLIEST_WEIBO_MONTH = "2010-05"


def prev_month(ym: str) -> str:
    """Return YYYY-MM immediately preceding ym."""
    year, month = map(int, ym.split("-"))
    if month == 1:
        return f"{year - 1:04d}-12"
    return f"{year:04d}-{month - 1:02d}"


def month_date_bounds(ym: str) -> tuple[str, str]:
    """Return (YYYY-MM-01, YYYY-MM-last_day) for a YYYY-MM string."""
    year, month = map(int, ym.split("-"))
    last_day = calendar.monthrange(year, month)[1]
    return f"{year:04d}-{month:02d}-01", f"{year:04d}-{month:02d}-{last_day:02d}"


def default_start_weibo_month() -> str:
    """Default backfill cursor starts at the month immediately before the current month."""
    today = datetime.now(CST).date()
    return prev_month(f"{today.year:04d}-{today.month:02d}")


def load_backfill_state(storage: KBStorage, state_filename: str = "backfill_state.json") -> dict[str, Any]:
    path = storage.meta_dir / state_filename
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {
        "weibo": {
            "next_month": default_start_weibo_month(),
            "stop_month": "2010-05",
            "original_only": True,
            "completed_months": [],
            "done": False,
        },
        "articles": {
            "baidu": {"next_page": 1, "done": False},
            "xfocus": {"next_page": 1, "done": False},
            "wechat": {"next_page": 1, "done": False},
        },
    }


def save_backfill_state(
    storage: KBStorage, state: dict[str, Any], state_filename: str = "backfill_state.json"
) -> Path:
    storage.ensure_dirs()
    state["updated_at"] = now_iso()
    path = storage.meta_dir / state_filename
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def run_weibo_backfill(
    storage: KBStorage,
    adapter: TombkeeperIOAdapter,
    state: dict[str, Any],
    months: int = 1,
    start_month: Optional[str] = None,
    stop_month: Optional[str] = None,
    original_only: Optional[bool] = None,
    max_pages_per_month: int = 120,
    state_filename: str = "backfill_state.json",
) -> dict[str, Any]:
    w_state = state.setdefault(
        "weibo",
        {
            "next_month": default_start_weibo_month(),
            "stop_month": "2025-01",
            "original_only": True,
            "completed_months": [],
            "done": False,
        },
    )
    if start_month:
        w_state["next_month"] = start_month
        w_state["done"] = False
    if stop_month:
        w_state["stop_month"] = max(stop_month, EARLIEST_WEIBO_MONTH)
        if w_state["next_month"] >= w_state["stop_month"]:
            w_state["done"] = False
    if original_only is not None:
        w_state["original_only"] = original_only

    target_stop = w_state.get("stop_month") or "2025-01"
    orig_flag = bool(w_state.get("original_only", True))
    processed: list[dict[str, Any]] = []
    total_fetched = 0

    for _ in range(months):
        cursor = w_state["next_month"]
        if w_state.get("done") or cursor < target_stop or cursor < EARLIEST_WEIBO_MONTH:
            w_state["done"] = True
            print(f"[backfill:weibo] Cursor {cursor} reached stop_month {target_stop}; nothing to do.", flush=True)
            break

        s_date, e_date = month_date_bounds(cursor)
        print(
            f"[backfill:weibo] Fetching {cursor} ({s_date}..{e_date}, original_only={orig_flag}, max_pages={max_pages_per_month})...",
            flush=True,
        )
        docs = adapter.fetch_weibo_range(
            start_date=s_date,
            end_date=e_date,
            max_pages=max_pages_per_month,
            original_only=orig_flag,
        )
        upsert_stats = storage.upsert_documents(docs)
        total_fetched += len(docs)
        processed.append({"month": cursor, "fetched": len(docs), "upsert": upsert_stats})

        completed = set(w_state.get("completed_months", []))
        completed.add(cursor)
        w_state["completed_months"] = sorted(completed)
        nxt = prev_month(cursor)
        w_state["next_month"] = nxt
        if nxt < target_stop or nxt < EARLIEST_WEIBO_MONTH:
            w_state["done"] = True
        save_backfill_state(storage, state, state_filename=state_filename)

    return {
        "processed_months": processed,
        "total_fetched": total_fetched,
        "next_month": w_state["next_month"],
        "stop_month": target_stop,
        "done": w_state["done"],
    }


def run_article_backfill(
    storage: KBStorage,
    adapter: TombkeeperIOAdapter,
    state: dict[str, Any],
    section: str,
    pages_per_run: int = 10,
    reset: bool = False,
    state_filename: str = "backfill_state.json",
) -> dict[str, Any]:
    a_state = state.setdefault("articles", {}).setdefault(section, {"next_page": 1, "done": False})
    if reset:
        a_state["next_page"] = 1
        a_state["done"] = False

    if a_state.get("done"):
        print(f"[backfill:{section}] Already completed; use --reset-cursor to re-scan.", flush=True)
        return {"section": section, "fetched": 0, "done": True, "next_page": a_state["next_page"]}

    existing_full_ids = {
        d.id for d in storage.iter_documents() if d.source == section and not d.is_truncated
    }
    start_page = int(a_state.get("next_page", 1))
    print(
        f"[backfill:{section}] Fetching pages {start_page}..{start_page + pages_per_run - 1} "
        f"(skipping {len(existing_full_ids)} existing articles)...",
        flush=True,
    )
    docs, next_page, has_more = adapter.fetch_articles_page_range(
        section=section,
        start_page=start_page,
        max_pages=pages_per_run,
        fetch_full=True,
        existing_full_ids=existing_full_ids,
    )
    upsert_stats = storage.upsert_documents(docs)
    a_state["next_page"] = next_page
    a_state["done"] = not has_more
    save_backfill_state(storage, state, state_filename=state_filename)
    return {
        "section": section,
        "start_page": start_page,
        "next_page": next_page,
        "done": a_state["done"],
        "fetched": len(docs),
        "upsert": upsert_stats,
    }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Resumable historical backfill for tombkeeper.io.")
    parser.add_argument("--kb-dir", help="Knowledge base directory")
    parser.add_argument(
        "--target",
        choices=["weibo", "baidu", "xfocus", "wechat", "all"],
        default="weibo",
        help="Which archive to backfill (default: weibo)",
    )
    parser.add_argument("--months", type=int, default=1, help="Number of historical Weibo months to backfill")
    parser.add_argument("--start-month", help="Override Weibo cursor start month YYYY-MM")
    parser.add_argument("--stop-month", help="Stop Weibo backfill once passing YYYY-MM (default: 2025-01)")
    parser.add_argument(
        "--original-only",
        dest="original_only",
        action="store_true",
        default=None,
        help="Only backfill original Weibo posts (isOriginal=true)",
    )
    parser.add_argument(
        "--all-posts",
        dest="original_only",
        action="store_false",
        help="Include reposts when backfilling Weibo",
    )
    parser.add_argument("--max-pages-per-month", type=int, default=120, help="Max pages per Weibo month (5 posts/page)")
    parser.add_argument("--pages-per-run", type=int, default=12, help="Pages per run for article sections")
    parser.add_argument("--state-file", default="backfill_state.json", help="Cursor filename under kb/meta/")
    parser.add_argument("--reset-cursor", action="store_true", help="Reset article cursor to page 1")
    parser.add_argument("--min-delay", type=float, default=1.5)
    parser.add_argument("--max-delay", type=float, default=2.5)
    parser.add_argument("--no-rebuild-index", action="store_true")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    storage = KBStorage(resolve_kb_dir(args.kb_dir))
    storage.ensure_dirs()
    state_filename = args.state_file
    state = load_backfill_state(storage, state_filename=state_filename)
    adapter = TombkeeperIOAdapter(min_delay=args.min_delay, max_delay=args.max_delay)

    summary: dict[str, Any] = {}
    if args.target in ("baidu", "xfocus", "wechat"):
        summary[args.target] = run_article_backfill(
            storage,
            adapter,
            state,
            section=args.target,
            pages_per_run=args.pages_per_run,
            reset=args.reset_cursor,
            state_filename=state_filename,
        )
    elif args.target == "weibo":
        summary["weibo"] = run_weibo_backfill(
            storage,
            adapter,
            state,
            months=args.months,
            start_month=args.start_month,
            stop_month=args.stop_month,
            original_only=args.original_only,
            max_pages_per_month=args.max_pages_per_month,
            state_filename=state_filename,
        )
    else:
        # target == "all": politely advance any unfinished historical blog first, then 1 slice of Weibo
        for sec in ("xfocus", "baidu"):
            if not state.get("articles", {}).get(sec, {}).get("done", False):
                summary[sec] = run_article_backfill(
                    storage,
                    adapter,
                    state,
                    section=sec,
                    pages_per_run=args.pages_per_run,
                    state_filename=state_filename,
                )
        summary["weibo"] = run_weibo_backfill(
            storage,
            adapter,
            state,
            months=args.months,
            start_month=args.start_month,
            stop_month=args.stop_month,
            original_only=args.original_only,
            max_pages_per_month=args.max_pages_per_month,
            state_filename=state_filename,
        )

    if not args.no_rebuild_index:
        summary["index"] = ensure_index(storage)

    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
