#!/usr/bin/env python3
"""Zero-conflict local Mac historical backfill runner designed to run alongside GitHub Actions.

Uses a separate cursor file (kb/meta/backfill_state_local.json) and defaults to the
earlier half of the archive (2017-12 -> 2010-05) while GitHub Actions works backward
from 2026 -> 2018. Because the two runners write to non-overlapping YYYY-MM.jsonl files,
there are zero merge conflicts when pushing after each month.

Examples:
  # Fetch + tag (if TK_LLM_API_KEY/DASHSCOPE_API_KEY is exported) 2017-12 -> 2010-05 and push every month
  python3 scripts/backfill_local.py

  # Pure raw-text fast backfill (zero LLM calls, zero GitHub Actions minutes)
  python3 scripts/backfill_local.py --skip-tag --max-months 12
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Optional

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.adapters.tombkeeper_io import TombkeeperIOAdapter
from scripts.backfill import load_backfill_state, run_weibo_backfill
from scripts.distill import StdlibLLMClient, run_stage1_tagging
from scripts.indexer import ensure_index
from scripts.schema import resolve_kb_dir
from scripts.storage import KBStorage

LOCAL_STATE_FILE = "backfill_state_local.json"


def _git_sync_push(repo_root: Path, month_label: str) -> bool:
    """Commit local month files, rebase onto origin/main, and push cleanly."""
    subprocess.run(["git", "-C", str(repo_root), "add", "kb/raw", "kb/meta"], check=True)
    diff = subprocess.run(["git", "-C", str(repo_root), "diff", "--cached", "--quiet"], check=False)
    if diff.returncode == 0:
        print(f"[local-backfill] Nothing new to commit for {month_label}.", flush=True)
        return True

    subprocess.run(
        ["git", "-C", str(repo_root), "commit", "-m", f"chore(kb): local backfill {month_label}"],
        check=True,
    )
    for attempt in range(1, 6):
        rebase = subprocess.run(
            ["git", "-C", str(repo_root), "pull", "--rebase", "origin", "main"],
            capture_output=True,
            text=True,
            check=False,
        )
        if rebase.returncode != 0:
            err_txt = (rebase.stderr or rebase.stdout).strip()
            if "CONFLICT" in err_txt:
                print(f"[local-backfill] git rebase conflict:\n{err_txt}", file=sys.stderr)
                return False
            wait_s = min(30, 4 * attempt)
            print(
                f"[local-backfill] git pull network hiccup (attempt {attempt}/5), retrying in {wait_s}s: {err_txt}",
                flush=True,
            )
            time.sleep(wait_s)
            continue

        push = subprocess.run(
            ["git", "-C", str(repo_root), "push", "origin", "main"],
            capture_output=True,
            text=True,
            check=False,
        )
        if push.returncode == 0:
            print(f"[local-backfill] Pushed {month_label} cleanly to origin/main.", flush=True)
            return True
        wait_s = min(30, 4 * attempt)
        print(f"[local-backfill] git push hiccup/race (attempt {attempt}/5), retrying in {wait_s}s...", flush=True)
        time.sleep(wait_s)

    print(
        f"[local-backfill] Warning: GitHub push deferred for {month_label} (saved locally; will push with next month).",
        flush=True,
    )
    return True


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Zero-conflict local backfill runner (works alongside GitHub Actions).")
    parser.add_argument("--kb-dir", help="Knowledge base directory")
    parser.add_argument("--start-month", help="Initial start month YYYY-MM (default on fresh cursor: 2017-12)")
    parser.add_argument("--stop-month", default="2010-05", help="Stop month YYYY-MM (default: 2010-05)")
    parser.add_argument("--max-months", type=int, default=96, help="Max months to process in this session (default: 96)")
    parser.add_argument("--all-posts", action="store_true", help="Include reposts (default: original only)")
    parser.add_argument("--skip-tag", action="store_true", help="Only fetch raw Weibo text (skip Stage-1 LLM tagging)")
    parser.add_argument("--no-push", action="store_true", help="Do not git commit/push after each month")
    parser.add_argument("--sleep-between-months", type=float, default=8.0, help="Pause seconds between months")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    storage = KBStorage(resolve_kb_dir(args.kb_dir))
    storage.ensure_dirs()
    repo_root = storage.root if (storage.root / ".git").exists() else storage.root.parent

    state_path = storage.meta_dir / LOCAL_STATE_FILE
    state = load_backfill_state(storage, state_filename=LOCAL_STATE_FILE)
    initial_start = args.start_month
    if not state_path.exists() and not initial_start:
        initial_start = "2017-12"

    adapter = TombkeeperIOAdapter(min_delay=2.0, max_delay=3.2)
    llm_client = StdlibLLMClient()
    can_tag = (not args.skip_tag) and bool(llm_client.api_key)
    if not args.skip_tag and not llm_client.api_key:
        print(
            "[local-backfill] Note: TK_LLM_API_KEY / DASHSCOPE_API_KEY not set locally; "
            "fetching raw posts only (still immediately searchable via FTS5, and cloud can tag later).",
            flush=True,
        )

    try:
        for step in range(args.max_months):
            res = None
            backoff_schedule = [15, 30, 60, 90, 120, 180, 240]
            for m_attempt in range(1, len(backoff_schedule) + 2):
                try:
                    res = run_weibo_backfill(
                        storage,
                        adapter,
                        state,
                        months=1,
                        start_month=initial_start if step == 0 else None,
                        stop_month=args.stop_month,
                        original_only=(not args.all_posts),
                        max_pages_per_month=120,
                        state_filename=LOCAL_STATE_FILE,
                    )
                    break
                except Exception as exc:
                    if m_attempt > len(backoff_schedule):
                        raise
                    wait_s = backoff_schedule[m_attempt - 1]
                    print(
                        f"[local-backfill] Transient error ({exc}); cooling down {wait_s}s ({m_attempt}/{len(backoff_schedule)})...",
                        flush=True,
                    )
                    time.sleep(wait_s)
            assert res is not None
            processed = res["processed_months"]
            if not processed:
                print("[local-backfill] Reached stop_month; all done!", flush=True)
                break

            month_label = processed[0]["month"]
            if can_tag:
                run_stage1_tagging(
                    storage,
                    llm_fn=llm_client.complete,
                    model=llm_client.fast_model,
                    batch_size=12,
                )

            ensure_index(storage)
            if not args.no_push:
                ok = _git_sync_push(repo_root, month_label)
                if not ok:
                    return 1

            if res["done"]:
                print("[local-backfill] Completed full local target range!", flush=True)
                break
            if args.sleep_between_months > 0:
                time.sleep(args.sleep_between_months)
    except KeyboardInterrupt:
        print("\n[local-backfill] Interrupted cleanly. Progress up to the last completed month is saved.", flush=True)
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
