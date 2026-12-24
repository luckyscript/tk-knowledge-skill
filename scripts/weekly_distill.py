"""Durable, bounded incremental topic additions, independent of daily ingestion."""

from __future__ import annotations

import json
import re
import time
from typing import Any, Callable

from .build_star_map import clean_title
from .prompts import TOPIC_TAXONOMY, topic_to_slug
from .storage import KBStorage

PENDING_FILE = "pending_compile.json"
SECTION = "## 增量观点（每周）"


def load_pending(storage: KBStorage) -> set[tuple[str, str]]:
    path = storage.meta_dir / PENDING_FILE
    if not path.exists():
        return set()
    records = json.loads(path.read_text(encoding="utf-8"))
    return {(row["topic"], row["id"]) for row in records}


def save_pending(storage: KBStorage, pending: set[tuple[str, str]]) -> None:
    storage.ensure_dirs()
    path = storage.meta_dir / PENDING_FILE
    if not pending and not path.exists():
        return
    content = json.dumps(
        [{"topic": topic, "id": doc_id} for topic, doc_id in sorted(pending)],
        ensure_ascii=False, indent=2,
    ) + "\n"
    if not path.exists() or path.read_text(encoding="utf-8") != content:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(content, encoding="utf-8")
        tmp.replace(path)


def enqueue_pending(storage: KBStorage, newly_tagged_ids: set[str], min_score: int = 4) -> int:
    """Commit the worklist with the tags, not with a later compilation."""
    pending = load_pending(storage)
    previous = len(pending)
    tags = storage.load_all_tags()
    for doc in storage.iter_documents():
        if doc.id not in newly_tagged_ids:
            continue
        tag = tags.get(doc.id)
        if tag and (tag.value_score >= min_score or (doc.source != "weibo" and tag.value_score >= 3)):
            pending.update((topic, doc.id) for topic in tag.topics if topic in TOPIC_TAXONOMY)
    save_pending(storage, pending)
    return len(pending) - previous


def _already_cited(text: str, doc_id: str) -> bool:
    # Legacy dossiers sometimes use an unprefixed Weibo id.
    ids = [doc_id]
    if doc_id.startswith("weibo:"):
        ids.append(doc_id.split(":", 1)[1])
    return any(re.search(r"\[\d{4}-\d{2}-\d{2}\s*\|\s*" + re.escape(i) + r"\]", text) for i in ids)


def _parse_additions(reply: str, expected: set[str]) -> list[dict[str, str]]:
    reply = re.sub(r"<think>[\s\S]*?</think>", "", reply).strip()
    if reply.startswith("```"):
        reply = re.sub(r"^\x60{3}(?:json)?\s*|\s*\x60{3}$", "", reply).strip()
    rows = json.loads(reply)
    if not isinstance(rows, list) or len(rows) != len(expected):
        raise ValueError("Weekly compiler must return exactly one row per requested source")
    seen: set[str] = set()
    result = []
    for row in rows:
        doc_id, title, summary = (row.get(k) for k in ("id", "title", "summary"))
        if doc_id not in expected or doc_id in seen:
            raise ValueError("Unexpected or duplicate source ID")
        if not isinstance(title, str) or not isinstance(summary, str):
            raise ValueError("Missing title or summary")
        title, summary = title.strip(), summary.strip()
        # Model output must be plain, bounded text; citations are supplied by trusted source records.
        if not (1 <= len(title) <= 80 and 8 <= len(summary) <= 350):
            raise ValueError("Weekly edit exceeds the bounded-text contract")
        if any(ch in title + summary for ch in ("\n", "\r", "[", "]", "#", "`", "<", ">")):
            raise ValueError("Weekly edit contains unsupported Markdown or citations")
        seen.add(doc_id)
        result.append({"id": doc_id, "title": title, "summary": summary})
    return result


def run_weekly_compile(
    storage: KBStorage,
    llm_fn: Callable[[str, str, str], str],
    model: str,
    limit: int = 40,
    batch_size: int = 8,
    target_topics: list[str] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Append small cited paragraphs; never send or replace complete topic dossiers.

    Pending work survives model failures. A source already cited by a manual rebuild
    (or a previous interrupted attempt) is acknowledged without generating a duplicate.
    """
    if limit <= 0 or batch_size <= 0:
        raise ValueError("Weekly limit and batch size must be positive")
    pending = load_pending(storage)
    docs = {d.id: d for d in storage.iter_documents()}
    tags = storage.load_all_tags()
    chosen = sorted(
        (p for p in pending if not target_topics or p[0] in target_topics),
        key=lambda p: (docs[p[1]].published_at if p[1] in docs else "", p),
    )[:limit]
    if dry_run:
        return {"pending": len(pending), "selected": len(chosen), "dry_run": True}
    deadline = time.monotonic() + 20 * 60
    processed = 0
    changed: set[str] = set()
    failures: list[str] = []
    for topic in sorted({p[0] for p in chosen}):
        if failures or time.monotonic() >= deadline:
            break
        path = storage.topics_dir / f"{topic_to_slug(topic)}.md"
        old = path.read_text(encoding="utf-8") if path.exists() else ""
        ids = [doc_id for t, doc_id in chosen if t == topic]
        for doc_id in list(ids):
            if _already_cited(old, doc_id):
                pending.discard((topic, doc_id))
                ids.remove(doc_id)
                processed += 1
        save_pending(storage, pending)
        for offset in range(0, len(ids), batch_size):
            if time.monotonic() >= deadline:
                break
            batch = ids[offset:offset + batch_size]
            if any(doc_id not in docs or doc_id not in tags for doc_id in batch):
                failures.append(f"{topic}: missing source or tag; retained pending")
                break
            # Only a bounded outline, never the 50k-character existing dossier.
            outline = "\n".join(line for line in old.splitlines() if line.startswith(("## ", "### ")))[:3500]
            materials = [
                {"id": doc_id, "date": docs[doc_id].date_str,
                 "text": docs[doc_id].full_context[:1600], "takeaway": tags[doc_id].takeaway[:350]}
                for doc_id in batch
            ]
            try:
                reply = llm_fn(
                    "你是 TK 知识库专题编辑。仅概括给定原始材料，有不确定性必须明确。"
                    "输出 JSON 数组，每条 source 对应一条 {id,title,summary}；标题 <= 80 字，摘要 8-350 字，"
                    "纯文本，无 Markdown、引用标记或链接。不要重写旧文，不要编造新事实。",
                    f"专题：{topic}\n现有标题（仅用于避免重复）：\n{outline}\n新增材料：\n"
                    + json.dumps(materials, ensure_ascii=False),
                    model,
                )
                additions = _parse_additions(reply, set(batch))
            except Exception as exc:
                # Do not disclose prompt or provider response in public workflow logs.
                failures.append(f"{topic}: {type(exc).__name__}; retained {len(batch)} pending")
                print(f"[distill:weekly] {failures[-1]}", flush=True)
                break
            prefix = old or f"# {topic}\n"
            if SECTION not in prefix:
                prefix += "\n" + SECTION + "\n"
            # Maintain parser compatibility for legacy topics that use bold headings, not ###.
            uses_sections = not old or bool(re.search(r"^###\s", old, re.MULTILINE))
            existing_titles = {clean_title(m.group(1)) for m in re.finditer(r"^###\s+(.+)$", prefix, re.MULTILINE)}
            existing_titles.update(clean_title(m.group(1)) for m in re.finditer(r"^\*\*(.+?)\*\*", prefix, re.MULTILINE))
            blocks = []
            for row in additions:
                doc_id = row["id"]
                title = row["title"]
                if clean_title(title) in existing_titles:
                    title += f"（{doc_id}）"
                existing_titles.add(clean_title(title))
                heading = f"### {title}" if uses_sections else f"**{title}**"
                blocks.append(f"{heading}\n\n- {row['summary']} [{docs[doc_id].date_str} | {doc_id}]\n")
            updated = prefix + "\n" + "\n".join(blocks)
            # All existing bytes remain untouched; only new blocks are appended.
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(updated, encoding="utf-8")
            tmp.replace(path)
            old = updated
            changed.add(path.name)
            pending.difference_update((topic, doc_id) for doc_id in batch)
            save_pending(storage, pending)
            processed += len(batch)
    return {"processed": processed, "pending": len(pending), "compiled_files": sorted(changed), "failures": failures}
