#!/usr/bin/env python3
"""Zero-conflict local Mac batch tagger for digesting historical untagged documents.

Features:
- Auto-loads local .env (gitignored) without external dependencies.
- Runs Stage-1 tagging in resumable chunks (default 120 docs / chunk), flushing every
  12-doc batch to kb/meta/tags/YYYY-MM.jsonl immediately.
- Automatically rides out transient network errors or Token Plan rolling rate limits
  with progressive cooldowns.
- Commits only kb/meta/tags (never touches INDEX.md) and runs git pull --rebase + push
  after each chunk so it stays 100% conflict-free with cloud Daily Sync.

Examples:
  # Tag all remaining historical docs in chunks of 120, pushing after each chunk
  python3 scripts/tag_local.py

  # Tag up to 600 docs in this session
  python3 scripts/tag_local.py --max-docs 600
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

from scripts.distill import StdlibLLMClient, run_stage1_tagging
from scripts.indexer import ensure_index
from scripts.schema import SKILL_ROOT, resolve_kb_dir
from scripts.storage import KBStorage


def load_dotenv(env_path: Path) -> bool:
    """Load KEY=VALUE pairs from a local .env file without overriding existing env vars."""
    if not env_path.exists():
        return False
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key and key not in os.environ:
            os.environ[key] = val
    return True


def _git_push_tags(repo_root: Path, label: str) -> bool:
    """Commit only kb/meta/tags, rebase onto origin/main, and push with network retries."""
    subprocess.run(["git", "-C", str(repo_root), "add", "kb/meta/tags"], check=True)
    diff = subprocess.run(["git", "-C", str(repo_root), "diff", "--cached", "--quiet"], check=False)
    if diff.returncode == 0:
        return True

    subprocess.run(
        ["git", "-C", str(repo_root), "commit", "-m", f"chore(kb): local batch tag ({label})"],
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
                print(f"[local-tag] git rebase conflict:\n{err_txt}", file=sys.stderr)
                return False
            wait_s = min(30, 4 * attempt)
            print(f"[local-tag] git pull hiccup ({attempt}/5), retrying in {wait_s}s...", flush=True)
            time.sleep(wait_s)
            continue

        push = subprocess.run(
            ["git", "-C", str(repo_root), "push", "origin", "main"],
            capture_output=True,
            text=True,
            check=False,
        )
        if push.returncode == 0:
            print(f"[local-tag] Pushed tags ({label}) cleanly to origin/main.", flush=True)
            return True
        wait_s = min(30, 4 * attempt)
        print(f"[local-tag] git push hiccup/race ({attempt}/5), retrying in {wait_s}s...", flush=True)
        time.sleep(wait_s)

    print(f"[local-tag] Warning: push deferred for ({label}); saved locally and will push next chunk.", flush=True)
    return True


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Resumable local Stage-1 batch tagger with auto-push.")
    parser.add_argument("--kb-dir", help="Knowledge base directory")
    parser.add_argument("--env-file", help="Optional .env path (default: <repo>/.env)")
    parser.add_argument("--chunk-docs", type=int, default=120, help="Docs tagged per git commit/push chunk (default: 120)")
    parser.add_argument("--batch-size", type=int, default=12, help="Docs per LLM API request (default: 12)")
    parser.add_argument("--max-docs", type=int, default=None, help="Optional cap on total docs tagged in this session")
    parser.add_argument("--no-push", action="store_true", help="Do not git commit/push after each chunk")
    parser.add_argument("--sleep-between-chunks", type=float, default=5.0, help="Pause seconds between chunks")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    env_path = Path(args.env_file).expanduser().resolve() if args.env_file else (SKILL_ROOT / ".env")
    if load_dotenv(env_path):
        print(f"[local-tag] Loaded environment from {env_path}", flush=True)

    client = StdlibLLMClient()
    if not client.api_key or "REPLACE_ME" in client.api_key:
        print(
            f"[local-tag] Missing real API key. Please set TK_LLM_API_KEY in {env_path} or your shell.",
            file=sys.stderr,
        )
        return 1

    storage = KBStorage(resolve_kb_dir(args.kb_dir))
    storage.ensure_dirs()
    repo_root = storage.root if (storage.root / ".git").exists() else storage.root.parent

    total_tagged_session = 0
    cooldowns = [30, 60, 120, 300, 600]
    consecutive_errors = 0

    print(
        f"[local-tag] Starting with provider={client.provider}, model={client.fast_model}, "
        f"chunk_docs={args.chunk_docs}, batch_size={args.batch_size}",
        flush=True,
    )

    try:
        while True:
            remaining_cap = None
            if args.max_docs is not None:
                remaining_cap = args.max_docs - total_tagged_session
                if remaining_cap <= 0:
                    print(f"[local-tag] Reached --max-docs={args.max_docs}. Stopping cleanly.", flush=True)
                    break

            chunk_limit = min(args.chunk_docs, remaining_cap) if remaining_cap is not None else args.chunk_docs

            try:
                res = run_stage1_tagging(
                    storage,
                    llm_fn=client.complete,
                    model=client.fast_model,
                    batch_size=args.batch_size,
                    limit=chunk_limit,
                    dry_run=False,
                )
                consecutive_errors = 0
            except Exception as exc:
                consecutive_errors += 1
                if consecutive_errors > len(cooldowns):
                    print(f"[local-tag] Too many consecutive errors ({exc}); stopping.", file=sys.stderr)
                    return 1
                wait_s = cooldowns[consecutive_errors - 1]
                print(
                    f"[local-tag] Transient/rate-limit error ({exc}); cooling down {wait_s}s "
                    f"({consecutive_errors}/{len(cooldowns)})...",
                    flush=True,
                )
                time.sleep(wait_s)
                continue

            tagged_now = int(res.get("tagged_count", 0))
            if tagged_now == 0:
                print("[local-tag] All documents are 100% tagged! Nothing left to do.", flush=True)
                break

            total_tagged_session += tagged_now
            all_total = sum(1 for _ in storage.iter_documents())
            all_tagged = len(storage.load_all_tags())
            filtered_cnt = len(res.get("filtered_ids") or [])
            print(
                f"[local-tag] Chunk done: +{tagged_now} (filtered={filtered_cnt}) | "
                f"Progress: {all_tagged}/{all_total} ({all_tagged * 100.0 / max(1, all_total):.1f}%)",
                flush=True,
            )

            ensure_index(storage)
            if not args.no_push:
                ok = _git_push_tags(repo_root, f"+{tagged_now}, {all_tagged}/{all_total}")
                if not ok:
                    return 1

            if args.sleep_between_chunks > 0:
                time.sleep(args.sleep_between_chunks)
    except KeyboardInterrupt:
        print(
            f"\n[local-tag] Interrupted cleanly. Tagged {total_tagged_session} docs this session; "
            "all completed 12-doc batches are saved on disk.",
            flush=True,
        )
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
