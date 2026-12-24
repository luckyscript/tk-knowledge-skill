#!/usr/bin/env python3
"""Two-stage LLM distillation pipeline for tk-knowledge-skill.

Zero third-party dependencies (uses stdlib urllib for OpenAI-compatible and Gemini REST APIs).

Configuration via environment variables:
  TK_LLM_PROVIDER     : "bailian" (alias: "dashscope"/"aliyun"), "openai" (default, works with
                        OpenAI/DeepSeek/OpenRouter/OneAPI), or "gemini".
                        If unset and DASHSCOPE_API_KEY is present, auto-selects "bailian".
  TK_LLM_API_KEY      : API key (also falls back to DASHSCOPE_API_KEY / OPENAI_API_KEY / GEMINI_API_KEY)
  TK_LLM_BASE_URL     : Base URL override. Provider defaults:
                        - bailian: https://dashscope.aliyuncs.com/compatible-mode/v1
                          (override for intl: https://dashscope-intl.aliyuncs.com/compatible-mode/v1
                           or workspace: https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/compatible-mode/v1)
                        - openai : https://api.openai.com/v1
  TK_LLM_MODEL_FAST   : Stage-1 tagging model (defaults: bailian=qwen-turbo, openai=gpt-4o-mini, gemini=gemini-2.5-flash)
  TK_LLM_MODEL_STRONG : Stage-2 compile model (defaults: bailian=qwen-plus, openai=gpt-4o, gemini=gemini-2.5-pro)
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Callable, Optional
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.indexer import ensure_index
from scripts.prompts import (
    TOPIC_TAXONOMY,
    build_compile_topic_prompt,
    build_map_era_prompt,
    build_reduce_topic_prompt,
    build_tag_prompt,
    topic_to_slug,
)
from scripts.schema import CST, SKILL_ROOT, Document, TagRecord, now_iso, resolve_kb_dir
from scripts.storage import KBStorage
from scripts.weekly_distill import load_pending, save_pending, run_weekly_compile

LLMCallable = Callable[[str, str, str], str]


PROVIDER_PRESETS: dict[str, dict[str, str]] = {
    "bailian": {
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "fast_model": "qwen-turbo",
        "strong_model": "qwen-plus",
    },
    "openai": {
        "base_url": "https://api.openai.com/v1",
        "fast_model": "gpt-4o-mini",
        "strong_model": "gpt-4o",
    },
    "gemini": {
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "fast_model": "gemini-2.5-flash",
        "strong_model": "gemini-2.5-pro",
    },
}

_THINK_TAG_RE = re.compile(r"<think>[\s\S]*?</think>\s*", re.IGNORECASE)


def _normalize_provider(raw: Optional[str]) -> str:
    val = (raw or "").strip().lower()
    if not val:
        if os.environ.get("DASHSCOPE_API_KEY", "").strip():
            return "bailian"
        if os.environ.get("GEMINI_API_KEY", "").strip() and not os.environ.get("OPENAI_API_KEY", "").strip():
            return "gemini"
        return "openai"
    if val in ("bailian", "dashscope", "aliyun", "qwen"):
        return "bailian"
    return val


def _strip_think_tags(text: str) -> str:
    return _THINK_TAG_RE.sub("", text).strip()


class StdlibLLMClient:
    """Zero-dependency HTTP LLM client supporting Bailian (DashScope), OpenAI-compatible, and Gemini APIs."""

    def __init__(
        self,
        provider: Optional[str] = None,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        fast_model: Optional[str] = None,
        strong_model: Optional[str] = None,
        timeout: int = 300,
    ) -> None:
        self.provider = _normalize_provider(provider or os.environ.get("TK_LLM_PROVIDER"))
        preset = PROVIDER_PRESETS.get(self.provider, PROVIDER_PRESETS["openai"])

        key_fallbacks = {
            "bailian": os.environ.get("DASHSCOPE_API_KEY"),
            "gemini": os.environ.get("GEMINI_API_KEY"),
            "openai": os.environ.get("OPENAI_API_KEY") or os.environ.get("DASHSCOPE_API_KEY"),
        }
        self.api_key = (
            api_key
            or os.environ.get("TK_LLM_API_KEY")
            or key_fallbacks.get(self.provider)
            or ""
        ).strip()
        self.base_url = (
            base_url or os.environ.get("TK_LLM_BASE_URL") or preset["base_url"]
        ).strip().rstrip("/")
        self.fast_model = (
            fast_model or os.environ.get("TK_LLM_MODEL_FAST") or preset["fast_model"]
        ).strip()
        self.strong_model = (
            strong_model or os.environ.get("TK_LLM_MODEL_STRONG") or preset["strong_model"]
        ).strip()
        self.timeout = timeout

    def complete(self, system_prompt: str, user_prompt: str, model: str) -> str:
        if not self.api_key:
            raise RuntimeError(
                "Missing LLM API key. Set TK_LLM_API_KEY (or DASHSCOPE_API_KEY / OPENAI_API_KEY / GEMINI_API_KEY) "
                "before running distill.py."
            )
        if self.provider == "gemini":
            return self._call_gemini(system_prompt, user_prompt, model)
        # Both "bailian" (DashScope compatible-mode) and "openai" use OpenAI Chat Completions API
        return self._call_openai_compat(system_prompt, user_prompt, model)

    def _call_openai_compat(self, system_prompt: str, user_prompt: str, model: str, retries: int = 4) -> str:
        url = f"{self.base_url}/chat/completions"
        payload = {
            "model": model,
            "temperature": 0.2,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        data = json.dumps(payload).encode("utf-8")
        last_err: Optional[Exception] = None
        for attempt in range(retries):
            req = Request(
                url,
                data=data,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self.api_key}",
                },
                method="POST",
            )
            try:
                with urlopen(req, timeout=self.timeout) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                return _strip_think_tags(body["choices"][0]["message"]["content"])
            except HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")
                last_err = RuntimeError(f"LLM API ({self.provider}) error {exc.code}: {err_body}")
                if exc.code in (429, 500, 502, 503, 504) and attempt + 1 < retries:
                    time.sleep(2.5 * (2**attempt))
                    continue
                raise last_err from exc
            except (URLError, TimeoutError, HTTPException, OSError) as exc:
                last_err = RuntimeError(f"LLM API ({self.provider}) network/timeout error: {exc}")
                if attempt + 1 < retries:
                    time.sleep(3.0 * (2**attempt))
                    continue
                raise last_err from exc
        assert last_err is not None
        raise last_err

    def _call_gemini(self, system_prompt: str, user_prompt: str, model: str) -> str:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={self.api_key}"
        payload = {
            "system_instruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {"temperature": 0.2},
        }
        req = Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen(req, timeout=self.timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Gemini API error {exc.code}: {err_body}") from exc
        parts = body["candidates"][0]["content"]["parts"]
        return "".join(p.get("text", "") for p in parts)


def extract_json_array(raw_text: str) -> list[dict[str, Any]]:
    """Robustly parse a JSON array from LLM output (stripping <think> tags and markdown fences)."""
    cleaned = _strip_think_tags(raw_text)
    fence_match = re.search(r"```(?:json)?\s*(\[[\s\S]*?\])\s*```", cleaned)
    if fence_match:
        cleaned = fence_match.group(1)
    else:
        start = cleaned.find("[")
        end = cleaned.rfind("]")
        if start != -1 and end != -1 and end > start:
            cleaned = cleaned[start : end + 1]
    parsed = json.loads(cleaned)
    if not isinstance(parsed, list):
        raise ValueError("Expected JSON array from Stage-1 tagging model")
    return parsed


def _is_content_filter_error(exc: Exception) -> bool:
    """Detect provider content-moderation rejections (e.g. Bailian data_inspection_failed)."""
    msg = str(exc).lower()
    markers = (
        "data_inspection_failed",
        "inappropriate content",
        "content_filter",
        "content_management_policy",
        "prohibited_content",
        "sensitive content",
    )
    return any(m in msg for m in markers)


def _parse_stage1_reply(batch: list[Document], raw_reply: str, model: str) -> list[TagRecord]:
    parsed = extract_json_array(raw_reply)
    valid_ids = {d.id for d in batch}
    now_ts = now_iso()
    records: list[TagRecord] = []
    for obj in parsed:
        doc_id = str(obj.get("id", "")).strip()
        if doc_id not in valid_ids:
            continue
        score = max(1, min(5, int(obj.get("value_score", 2))))
        raw_topics = obj.get("topics") or ["其他"]
        topics = [t for t in raw_topics if t in TOPIC_TAXONOMY] or ["其他"]
        entities = [str(e).strip() for e in (obj.get("entities") or []) if str(e).strip()][:5]
        takeaway = str(obj.get("takeaway", "")).strip()
        records.append(
            TagRecord(
                id=doc_id,
                value_score=score,
                topics=topics,
                entities=entities,
                takeaway=takeaway,
                model=model,
                tagged_at=now_ts,
            )
        )
    return records


def run_stage1_tagging(
    storage: KBStorage,
    llm_fn: LLMCallable,
    model: str,
    batch_size: int = 12,
    limit: Optional[int] = None,
    since_days: Optional[int] = None,
    dry_run: bool = False,
    queue_min_score: Optional[int] = None,
) -> dict[str, Any]:
    """Tag untagged documents in batches and persist incrementally to meta/tags/YYYY-MM.jsonl.

    When since_days is provided (e.g. in daily mode), only considers untagged documents whose
    date_str is within the trailing N days so historical backlogs never stall daily runs.
    """
    all_docs = list(storage.iter_documents())
    existing_tags = storage.load_all_tags()
    doc_month_map = {d.id: d.year_month for d in all_docs}

    pending = [d for d in all_docs if d.id not in existing_tags]
    if since_days is not None and since_days > 0:
        cutoff = (datetime.now(CST).date() - timedelta(days=since_days)).isoformat()
        pending = [d for d in pending if d.date_str >= cutoff]
    pending.sort(key=lambda d: (d.published_at, d.id), reverse=True)
    if limit is not None:
        pending = pending[:limit]

    est_chars = sum(min(len(d.full_context), 1600) for d in pending)
    if dry_run or not pending:
        return {
            "dry_run": dry_run,
            "pending_count": len(pending),
            "batches": (len(pending) + batch_size - 1) // batch_size if pending else 0,
            "estimated_input_chars": est_chars,
            "tagged_count": 0,
            "filtered_ids": [],
            "new_high_value_topics": [],
        }

    total_written = 0
    pending_compile = load_pending(storage) if queue_min_score is not None else set()
    high_value_topics: set[str] = set()
    filtered_ids: list[str] = []

    def _tag_resilient(sub_batch: list[Document]) -> list[TagRecord]:
        sys_p, usr_p = build_tag_prompt(sub_batch)
        try:
            raw_reply = llm_fn(sys_p, usr_p, model)
            return _parse_stage1_reply(sub_batch, raw_reply, model)
        except Exception as exc:
            if not _is_content_filter_error(exc):
                raise
            if len(sub_batch) > 1:
                mid = len(sub_batch) // 2
                print(
                    f"[distill:tag] Content filter hit on batch of {len(sub_batch)}; "
                    f"bisecting into {mid} + {len(sub_batch) - mid}...",
                    flush=True,
                )
                return _tag_resilient(sub_batch[:mid]) + _tag_resilient(sub_batch[mid:])
            doc = sub_batch[0]
            print(
                f"[distill:tag] Skipping content-filtered doc {doc.id} (raw text preserved for FTS5 search).",
                flush=True,
            )
            filtered_ids.append(doc.id)
            return [
                TagRecord(
                    id=doc.id,
                    value_score=2,
                    topics=["其他"],
                    entities=[],
                    takeaway="[内容风控跳过自动打标，原文已完整保留可全文检索]",
                    model=f"{model}:filtered",
                    tagged_at=now_iso(),
                )
            ]

    total_batches = (len(pending) + batch_size - 1) // batch_size
    for b_idx, i in enumerate(range(0, len(pending), batch_size), 1):
        batch = pending[i : i + batch_size]
        print(f"[distill:tag] Batch {b_idx}/{total_batches} ({len(batch)} docs) via {model}...", flush=True)
        batch_records = _tag_resilient(batch)
        if batch_records:
            # Persist queue intent first, then tags. A failed tag write leaves a
            # retryable pending source rather than a tag with no pending work.
            if queue_min_score is not None:
                batch_docs = {doc.id: doc for doc in batch}
                for rec in batch_records:
                    if rec.value_score >= queue_min_score or (batch_docs[rec.id].source != "weibo" and rec.value_score >= 3):
                        pending_compile.update((topic, rec.id) for topic in rec.topics if topic in TOPIC_TAXONOMY)
                save_pending(storage, pending_compile)
            total_written += storage.upsert_tags(batch_records, doc_month_map)
            for rec in batch_records:
                if rec.value_score >= 4:
                    high_value_topics.update(rec.topics)

    return {
        "dry_run": False,
        "pending_count": len(pending),
        "tagged_count": total_written,
        "filtered_ids": filtered_ids,
        "new_high_value_topics": sorted(high_value_topics),
    }


def _partition_chronological_chunks(
    entries: list[tuple[Document, Optional[TagRecord]]],
    chunk_size: int = 20,
) -> list[tuple[str, list[tuple[Document, Optional[TagRecord]]]]]:
    """Partition entries chronologically into balanced era chunks."""
    ordered = sorted(entries, key=lambda pair: (pair[0].published_at, pair[0].id))
    chunks: list[tuple[str, list[tuple[Document, Optional[TagRecord]]]]] = []
    for i in range(0, len(ordered), chunk_size):
        slice_entries = ordered[i : i + chunk_size]
        start_ym = slice_entries[0][0].year_month
        end_ym = slice_entries[-1][0].year_month
        label = start_ym if start_ym == end_ym else f"{start_ym} ~ {end_ym}"
        chunks.append((label, slice_entries))
    return chunks


def _chunk_cache_key(entries: list[tuple[Document, Optional[TagRecord]]]) -> str:
    h = hashlib.sha256()
    for doc, tag in sorted(entries, key=lambda pair: pair[0].id):
        score = tag.value_score if tag else 0
        h.update(f"{doc.id}:{len(doc.full_context)}:{score}\n".encode("utf-8"))
    return h.hexdigest()[:16]


def run_stage2_compile(
    storage: KBStorage,
    llm_fn: LLMCallable,
    model: str,
    target_topics: Optional[list[str]] = None,
    min_score: int = 4,
    max_entries_per_topic: int = 160,
    incremental: bool = False,
    only_doc_ids: Optional[set[str]] = None,
    dry_run: bool = False,
    map_model: Optional[str] = None,
    map_reduce_threshold: int = 25,
    chunk_size: int = 20,
) -> dict[str, Any]:
    """Compile high-value tagged documents into distilled/topics/<slug>.md dossiers.

    Automatically switches to chronological Map-Reduce hierarchical compilation when a topic
    exceeds map_reduce_threshold entries, caching unchanged Era Digests under meta/era_digests/.
    """
    storage.ensure_dirs()
    all_docs = {d.id: d for d in storage.iter_documents()}
    all_tags = storage.load_all_tags()

    by_topic: dict[str, list[tuple[Document, Optional[TagRecord]]]] = {}
    for doc_id, doc in all_docs.items():
        tag = all_tags.get(doc_id)
        if not tag:
            continue
        is_long_article = doc.source != "weibo"
        if tag.value_score >= min_score or (is_long_article and tag.value_score >= 3):
            for t in tag.topics:
                if target_topics and t not in target_topics:
                    continue
                by_topic.setdefault(t, []).append((doc, tag))

    compiled_files: list[str] = []
    skipped_filtered_topics: list[str] = []
    plan_summary: dict[str, Any] = {}
    mapper_model = map_model or model

    for topic_name, entries in sorted(by_topic.items()):
        # Prioritize highest value_score, long articles, TK self-retweets, then recency
        entries.sort(
            key=lambda pair: (
                pair[1].value_score if pair[1] else 0,
                1 if pair[0].source != "weibo" else 0,
                max(pair[0].retweet_by_tk_count, pair[0].quoted_retweet_by_tk_count),
                pair[0].published_at,
            ),
            reverse=True,
        )
        # Filter the incremental worklist before applying the overall topic limit.
        selected = entries
        slug = topic_to_slug(topic_name)
        out_path = storage.topics_dir / f"{slug}.md"
        has_existing = out_path.exists()

        # In incremental mode with an existing dossier, only feed the newly added docs
        # rather than re-sending 100+ historical documents on every daily run.
        if incremental and has_existing and only_doc_ids is not None:
            selected = [pair for pair in selected if pair[0].id in only_doc_ids]
            if not selected:
                continue

        selected = selected[:max_entries_per_topic]
        use_map_reduce = (not (incremental and has_existing)) and len(selected) > map_reduce_threshold
        plan_summary[topic_name] = {
            "entries": len(selected),
            "strategy": "map_reduce" if use_map_reduce else ("incremental" if (incremental and has_existing) else "direct"),
        }
        if dry_run:
            continue

        try:
            if use_map_reduce:
                era_dir = storage.meta_dir / "era_digests" / slug
                era_dir.mkdir(parents=True, exist_ok=True)
                chunks = _partition_chronological_chunks(selected, chunk_size=chunk_size)
                era_digests: list[tuple[str, str]] = []
                for idx, (era_label, chunk_entries) in enumerate(chunks, 1):
                    cache_key = _chunk_cache_key(chunk_entries)
                    cache_file = era_dir / f"{idx:02d}_{cache_key}.md"
                    if cache_file.exists():
                        print(
                            f"[distill:map] Topic '{topic_name}' era {idx}/{len(chunks)} ({era_label}) [cache hit]",
                            flush=True,
                        )
                        digest_md = cache_file.read_text(encoding="utf-8").strip()
                    else:
                        print(
                            f"[distill:map] Topic '{topic_name}' era {idx}/{len(chunks)} ({era_label}, {len(chunk_entries)} docs) via {mapper_model}...",
                            flush=True,
                        )
                        m_sys, m_usr = build_map_era_prompt(topic_name, era_label, chunk_entries)
                        try:
                            digest_md = llm_fn(m_sys, m_usr, mapper_model).strip()
                            cache_file.write_text(digest_md + "\n", encoding="utf-8")
                        except Exception as map_exc:
                            if _is_content_filter_error(map_exc):
                                print(
                                    f"[distill:map] Content filter skipped era '{era_label}' for '{topic_name}'; continuing.",
                                    flush=True,
                                )
                                continue
                            raise
                    era_digests.append((era_label, digest_md))

                if not era_digests:
                    skipped_filtered_topics.append(topic_name)
                    continue

                print(
                    f"[distill:reduce] Topic '{topic_name}' synthesizing {len(era_digests)} era digests via {model}...",
                    flush=True,
                )
                r_sys, r_usr = build_reduce_topic_prompt(topic_name, era_digests)
                markdown = llm_fn(r_sys, r_usr, model).strip()
            else:
                existing_md = out_path.read_text(encoding="utf-8") if (incremental and out_path.exists()) else None
                print(
                    f"[distill:compile] Topic '{topic_name}' ({len(selected)} docs, incremental={bool(existing_md)}) via {model}...",
                    flush=True,
                )
                sys_p, usr_p = build_compile_topic_prompt(topic_name, selected, existing_markdown=existing_md)
                markdown = llm_fn(sys_p, usr_p, model).strip()
        except Exception as exc:
            if _is_content_filter_error(exc):
                print(
                    f"[distill:compile] Content filter skipped topic '{topic_name}'; preserving existing file and continuing.",
                    flush=True,
                )
                skipped_filtered_topics.append(topic_name)
                continue
            raise

        if not markdown.startswith("#"):
            markdown = f"# {topic_name}\n\n" + markdown
        out_path.write_text(markdown + "\n", encoding="utf-8")
        compiled_files.append(out_path.name)

    if not dry_run:
        refresh_index_md(storage)

    return {
        "dry_run": dry_run,
        "topics_matched": plan_summary,
        "compiled_files": compiled_files,
        "skipped_filtered_topics": skipped_filtered_topics,
    }


def append_daily_digest(storage: KBStorage, newly_tagged_ids: list[str]) -> Optional[Path]:
    """Append a concise Markdown summary of today's newly ingested/high-value posts."""
    if not newly_tagged_ids:
        return None
    all_docs = {d.id: d for d in storage.iter_documents()}
    all_tags = storage.load_all_tags()
    today = datetime.now(CST)
    month_file = storage.daily_dir / f"{today.strftime('%Y-%m')}.md"
    date_header = f"## {today.strftime('%Y-%m-%d')}"

    lines = [date_header, ""]
    picks: list[tuple[Document, Optional[TagRecord]]] = []
    for doc_id in newly_tagged_ids:
        if doc_id in all_docs:
            picks.append((all_docs[doc_id], all_tags.get(doc_id)))
    picks.sort(key=lambda pair: (pair[1].value_score if pair[1] else 0, pair[0].published_at), reverse=True)

    for doc, tag in picks[:10]:
        score_str = f"[{tag.value_score}/5]" if tag else ""
        topics_str = f" ({', '.join(tag.topics)})" if (tag and tag.topics) else ""
        summary = (tag.takeaway if (tag and tag.takeaway) else doc.body[:120].replace("\n", " "))
        lines.append(f"- **{doc.published_at}** {score_str}{topics_str} {summary} — [{doc.id}]({doc.url})")
    lines.append("")
    block = "\n".join(lines)

    storage.ensure_dirs()
    existing = month_file.read_text(encoding="utf-8") if month_file.exists() else f"# {today.strftime('%Y-%m')} 每日更新日志\n\n"
    if date_header in existing:
        # Replace today's section idempotently
        pattern = re.compile(rf"{re.escape(date_header)}[\s\S]*?(?=\n## |\Z)")
        updated = pattern.sub(block.rstrip(), existing)
    else:
        updated = existing.rstrip() + "\n\n" + block
    month_file.write_text(updated.rstrip() + "\n", encoding="utf-8")
    return month_file


def generate_yearly_archives(storage: KBStorage, min_score: int = 4) -> dict[str, Any]:
    """Deterministically generate human-readable yearly highlight almanacs from existing tags (zero LLM cost).

    Writes idempotently to distilled/archive/YYYY.md (only updating files whose content changed).
    """
    storage.ensure_dirs()
    all_docs = list(storage.iter_documents())
    all_tags = storage.load_all_tags()

    by_year: dict[str, list[tuple[Document, Optional[TagRecord]]]] = {}
    for doc in all_docs:
        year = doc.published_at[:4] if (doc.published_at and len(doc.published_at) >= 4 and doc.published_at[:4].isdigit()) else "unknown"
        by_year.setdefault(year, []).append((doc, all_tags.get(doc.id)))

    written_files: list[str] = []
    total_featured = 0
    year_stats: dict[str, dict[str, int]] = {}

    for year in sorted(y for y in by_year if y != "unknown"):
        items = by_year[year]
        source_counts: dict[str, int] = {}
        topic_counts: dict[str, int] = {}
        featured: list[tuple[Document, Optional[TagRecord]]] = []

        for doc, tag in items:
            source_counts[doc.source] = source_counts.get(doc.source, 0) + 1
            if tag:
                for t in tag.topics:
                    if t != "其他":
                        topic_counts[t] = topic_counts.get(t, 0) + 1
                if tag.value_score >= min_score or (doc.source != "weibo" and tag.value_score >= 3):
                    featured.append((doc, tag))

        if not featured:
            featured = [(d, t) for d, t in items if t and t.value_score >= 3] or items

        featured.sort(key=lambda pair: (pair[0].published_at, pair[0].id))
        total_featured += len(featured)
        year_stats[year] = {"total": len(items), "featured": len(featured)}

        src_desc = " / ".join(f"{k}: {v}" for k, v in sorted(source_counts.items()))
        top_topics = sorted(topic_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:6]
        topics_desc = " · ".join(f"{k} ({v})" for k, v in top_topics) or "暂无"

        lines = [
            f"# tombkeeper {year} 年精华编年史",
            "",
            f"- **年度收录**：共 `{len(items)}` 条（{src_desc}）",
            f"- **精选收录**：`{len(featured)}` 条（高价值评分 `≥ {min_score}/5` 或长文 `≥ 3/5`）",
            f"- **年度高频专题**：{topics_desc}",
            "",
        ]

        by_month: dict[str, list[tuple[Document, Optional[TagRecord]]]] = {}
        for pair in featured:
            ym = pair[0].year_month or f"{year}-00"
            by_month.setdefault(ym, []).append(pair)

        for ym in sorted(by_month.keys()):
            month_items = by_month[ym]
            lines.append(f"## {ym}（{len(month_items)} 条）")
            lines.append("")
            for doc, tag in month_items:
                score_str = f"[{tag.value_score}/5]" if tag else ""
                topics_str = f" ({', '.join(tag.topics)})" if (tag and tag.topics) else ""
                summary = (tag.takeaway if (tag and tag.takeaway) else doc.body[:120].replace("\n", " ")).strip()
                title_prefix = f"**《{doc.title.strip()}》** " if (doc.source != "weibo" and doc.title and doc.title.strip()) else ""
                lines.append(f"- **{doc.published_at}** {score_str}{topics_str} {title_prefix}{summary} — [{doc.id}]({doc.url})")
            lines.append("")

        content = "\n".join(lines).rstrip() + "\n"
        out_path = storage.archive_dir / f"{year}.md"
        if not out_path.exists() or out_path.read_text(encoding="utf-8") != content:
            out_path.write_text(content, encoding="utf-8")
            written_files.append(out_path.name)

    return {
        "years": len(year_stats),
        "total_featured": total_featured,
        "written_files": written_files,
        "year_stats": year_stats,
    }


def refresh_index_md(storage: KBStorage) -> Path:
    """Regenerate distilled/INDEX.md as the Tier-0 table of contents for all AI agents."""
    storage.ensure_dirs()
    all_docs = list(storage.iter_documents())
    all_tags = storage.load_all_tags()

    earliest = min((d.published_at for d in all_docs if d.published_at), default="暂无")
    latest = max((d.published_at for d in all_docs if d.published_at), default="暂无")

    source_counts: dict[str, int] = {}
    for d in all_docs:
        source_counts[d.source] = source_counts.get(d.source, 0) + 1
    src_desc = " / ".join(f"{k}: {v}" for k, v in sorted(source_counts.items())) or "暂无"

    topic_files = sorted(storage.topics_dir.glob("*.md"))
    lines = [
        "# tombkeeper 知识库蒸馏总索引（INDEX）",
        "",
        f"- **更新时间**：`{now_iso()}`",
        f"- **收录规模**：共 `{len(all_docs)}` 条（{src_desc}），已打标 `{len(all_tags)}` 条",
        f"- **时间跨度**：`{earliest}` ~ `{latest}`",
        "",
        "## 使用指引（面向 AI 智能体）",
        "",
        "1. 回答宏观方法论、思维模型或某领域系统观点时，优先阅读下方对应的蒸馏专题文档。",
        "2. 需要核实具体原话、冷门细节或对比不同年份观点时，使用 `scripts/query.py search` / `timeline` 检索原始归档。",
        "",
        "## 蒸馏专题目录",
        "",
    ]

    if not topic_files:
        lines.append("_尚未生成专题蒸馏文档。配置 LLM API 后先运行 `python3 scripts/distill.py --mode daily` 打标，再运行 `--mode weekly` 增量编译（全量重建使用 `--mode compile`）。_")
    else:
        for path in topic_files:
            content = path.read_text(encoding="utf-8")
            title_line = next((ln.lstrip("# ").strip() for ln in content.splitlines() if ln.startswith("# ")), path.stem)
            summary = ""
            in_overview = False
            for ln in content.splitlines():
                if ln.startswith("## 专题导览"):
                    in_overview = True
                    continue
                if in_overview:
                    if ln.startswith("## "):
                        break
                    if ln.strip():
                        summary = ln.strip()
                        break
            rel = f"topics/{path.name}"
            if summary:
                lines.append(f"- **[{title_line}]({rel})**：{summary[:140]}")
            else:
                lines.append(f"- **[{title_line}]({rel})**")

    archive_files = sorted(storage.archive_dir.glob("*.md"), reverse=True)
    if archive_files:
        lines.extend(["", "## 历史精华编年史（按年浏览）", ""])
        for path in archive_files:
            year = path.stem
            header_meta = ""
            for ln in path.read_text(encoding="utf-8").splitlines()[:8]:
                if ln.startswith("- **年度收录**："):
                    header_meta = ln.replace("- **年度收录**：", "").strip()
                elif ln.startswith("- **精选收录**："):
                    feat = ln.replace("- **精选收录**：", "").strip()
                    header_meta = f"{header_meta}；{feat}" if header_meta else feat
            if header_meta:
                lines.append(f"- **[{year} 年精华](archive/{path.name})**：{header_meta}")
            else:
                lines.append(f"- **[{year} 年精华](archive/{path.name})**")

    lines.append("")
    index_path = storage.distilled_dir / "INDEX.md"
    content = "\n".join(lines)
    # Do not create a new commit just because an unchanged index was regenerated.
    if index_path.exists():
        previous = index_path.read_text(encoding="utf-8")
        normalize = lambda text: re.sub(r"(?m)^- \*\*更新时间\*\*：`[^`]+`$", "- **更新时间**：", text)
        if normalize(previous) == normalize(content):
            return index_path
    index_path.write_text(content, encoding="utf-8")
    return index_path


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Two-stage LLM distillation pipeline for tk-knowledge-skill.")
    parser.add_argument("--kb-dir", help="Knowledge base directory")
    parser.add_argument(
        "--mode",
        choices=["tag", "compile", "daily", "weekly", "index-only", "archive"],
        default="daily",
        help="daily: tag and queue; weekly: bounded topic additions; compile: explicit full rebuild",
    )
    parser.add_argument("--topic", action="append", help="Restrict Stage-2 compilation to specific topic(s)")
    parser.add_argument("--batch-size", type=int, default=12, help="Posts per Stage-1 tagging LLM call")
    parser.add_argument("--limit", type=int, default=None, help="Max untagged documents to process in Stage-1")
    parser.add_argument(
        "--since-days",
        type=int,
        default=None,
        help="Only tag untagged docs published within the last N days (protects daily mode from historical backlogs)",
    )
    parser.add_argument("--min-score", type=int, default=4, help="Min value_score for Stage-2 topic compilation")
    parser.add_argument("--max-entries", type=int, default=160, help="Max high-value entries per topic for Stage-2")
    parser.add_argument("--map-threshold", type=int, default=25, help="Entry count above which Map-Reduce kicks in")
    parser.add_argument("--chunk-size", type=int, default=20, help="Entries per chronological Map chunk")
    parser.add_argument("--dry-run", action="store_true", help="Estimate work without calling LLM API")
    return parser


def _load_local_dotenv(env_path: Path) -> bool:
    """Load local .env KEY=VALUE pairs without overriding existing environment variables."""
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


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    _load_local_dotenv(SKILL_ROOT / ".env")
    storage = KBStorage(resolve_kb_dir(args.kb_dir))
    storage.ensure_dirs()

    if args.mode == "index-only":
        idx_path = refresh_index_md(storage)
        ensure_index(storage)
        print(f"Refreshed {idx_path}")
        return 0

    if args.mode == "archive":
        arch_res = generate_yearly_archives(storage, min_score=args.min_score)
        idx_path = refresh_index_md(storage)
        ensure_index(storage)
        print(json.dumps({"archive": arch_res, "index": str(idx_path)}, ensure_ascii=False, indent=2))
        return 0

    client = StdlibLLMClient(timeout=120 if args.mode == "weekly" else 300)

    if args.mode in ("tag", "daily"):
        before_ids = set(storage.load_all_tags())
        before_pending = load_pending(storage)
        res = run_stage1_tagging(
            storage,
            llm_fn=client.complete,
            model=client.fast_model,
            batch_size=args.batch_size,
            limit=args.limit,
            since_days=args.since_days,
            dry_run=args.dry_run,
            queue_min_score=args.min_score,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        if not args.dry_run:
            newly_tagged = set(storage.load_all_tags()) - before_ids
            queued = len(load_pending(storage) - before_pending)
            if args.mode == "daily":
                append_daily_digest(storage, sorted(newly_tagged))
                generate_yearly_archives(storage, min_score=args.min_score)
            refresh_index_md(storage)
            ensure_index(storage)
            print(f"Queued {queued} topic/source pairs for weekly compilation.")
        return 0

    if args.mode == "weekly":
        res = run_weekly_compile(
            storage, client.complete, client.strong_model,
            limit=args.limit if args.limit is not None else 40,
            target_topics=args.topic, dry_run=args.dry_run,
        )
        if not args.dry_run:
            refresh_index_md(storage)
            ensure_index(storage)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 1 if res.get("failures") else 0

    if args.mode == "compile":
        res = run_stage2_compile(
            storage,
            llm_fn=client.complete,
            model=client.strong_model,
            target_topics=args.topic,
            min_score=args.min_score,
            max_entries_per_topic=args.max_entries,
            incremental=False,
            dry_run=args.dry_run,
            map_model=client.fast_model,
            map_reduce_threshold=args.map_threshold,
            chunk_size=args.chunk_size,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    raise AssertionError(f"Unhandled mode: {args.mode}")


if __name__ == "__main__":
    raise SystemExit(main())
