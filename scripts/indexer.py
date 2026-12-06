"""Disposable local SQLite FTS5 (+ optional NumPy vector) index builder.

Zero third-party dependencies for Tier 1 (pure Python stdlib sqlite3 + FTS5).
Because .cache/index.db is purely derived from raw/ + meta/tags/, it is gitignored
and rebuilt automatically whenever source files change or on a fresh machine.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Optional

from .schema import Document, TagRecord
from .storage import KBStorage

SCHEMA_VERSION = "1"

# Match single CJK unified ideograph OR contiguous ASCII alphanumeric/underscore/hyphen token
_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")
_TOKEN_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]|[A-Za-z0-9_]+")
_QUERY_SEGMENT_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]+|[A-Za-z0-9_]+")


def tokenize_for_fts(text: str) -> str:
    """Tokenize mixed Chinese/English text for SQLite FTS5 without C extensions.

    Each CJK character becomes its own space-delimited token while ASCII words/numbers
    stay intact. Multi-character Chinese query terms are then matched via exact FTS5
    adjacent phrase queries (e.g. '网络安全' -> '"网 络 安 全"'), giving accurate
    substring matching + BM25 ranking with zero external dependencies.
    """
    if not text:
        return ""
    return " ".join(m.group(0).lower() for m in _TOKEN_RE.finditer(text))


def build_fts_query(raw_query: str, operator: str = "AND") -> str:
    """Convert a user/agent search query into an FTS5 MATCH expression."""
    clauses: list[str] = []
    for seg in _QUERY_SEGMENT_RE.findall(raw_query.strip()):
        if _CJK_RE.match(seg):
            if len(seg) == 1:
                clauses.append(f'"{seg}"')
            else:
                spaced = " ".join(seg)
                clauses.append(f'"{spaced}"')
        else:
            clauses.append(f'"{seg.lower()}"')
    if not clauses:
        return ""
    joiner = f" {operator} "
    return joiner.join(clauses)


def build_relaxed_fts_query(raw_query: str) -> str:
    """Fallback OR query using CJK bigrams + ASCII tokens when strict AND has 0 hits."""
    terms: list[str] = []
    for seg in _QUERY_SEGMENT_RE.findall(raw_query.strip()):
        if _CJK_RE.match(seg):
            if len(seg) <= 2:
                terms.append(f'"{" ".join(seg)}"')
            else:
                for i in range(len(seg) - 1):
                    terms.append(f'"{seg[i]} {seg[i + 1]}"')
        else:
            terms.append(f'"{seg.lower()}"')
    # Deduplicate while preserving order
    seen: set[str] = set()
    unique = [t for t in terms if not (t in seen or seen.add(t))]
    return " OR ".join(unique)


def _init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        PRAGMA journal_mode = WAL;
        PRAGMA synchronous = NORMAL;

        CREATE TABLE meta_kv (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE docs (
            rowid INTEGER PRIMARY KEY AUTOINCREMENT,
            id TEXT UNIQUE NOT NULL,
            source TEXT NOT NULL,
            author TEXT NOT NULL,
            published_at TEXT NOT NULL,
            date_str TEXT NOT NULL,
            year TEXT NOT NULL,
            is_original INTEGER NOT NULL,
            retweet_by_tk_count INTEGER NOT NULL DEFAULT 0,
            quoted_retweet_by_tk_count INTEGER NOT NULL DEFAULT 0,
            title TEXT,
            body TEXT NOT NULL,
            quoted_author TEXT,
            quoted_at TEXT,
            quoted_id TEXT,
            quoted_body TEXT,
            image_desc TEXT,
            has_images INTEGER NOT NULL DEFAULT 0,
            is_truncated INTEGER NOT NULL DEFAULT 0,
            url TEXT NOT NULL,
            source_url TEXT,
            full_context TEXT NOT NULL,
            value_score INTEGER NOT NULL DEFAULT 0,
            topics_json TEXT NOT NULL DEFAULT '[]',
            entities_json TEXT NOT NULL DEFAULT '[]',
            takeaway TEXT NOT NULL DEFAULT ''
        );

        CREATE INDEX idx_docs_date ON docs(date_str);
        CREATE INDEX idx_docs_source ON docs(source);
        CREATE INDEX idx_docs_year ON docs(year);
        CREATE INDEX idx_docs_score ON docs(value_score);

        CREATE VIRTUAL TABLE docs_fts USING fts5(
            title_tok,
            body_tok,
            quoted_tok,
            image_tok,
            meta_tok,
            content='',
            tokenize='unicode61 remove_diacritics 0'
        );
        """
    )


def rebuild_index(storage: KBStorage) -> dict[str, Any]:
    """Atomically rebuild .cache/index.db from plain-text raw/ and meta/tags/."""
    t0 = time.perf_counter()
    storage.ensure_dirs()
    fingerprint = storage.compute_source_fingerprint()
    tmp_db = storage.cache_dir / f"index.db.tmp.{os.getpid()}"
    if tmp_db.exists():
        tmp_db.unlink()

    tags_map: dict[str, TagRecord] = storage.load_all_tags()
    conn = sqlite3.connect(str(tmp_db))
    count = 0
    try:
        _init_schema(conn)
        cur = conn.cursor()

        for doc in storage.iter_documents():
            tag = tags_map.get(doc.id)
            value_score = tag.value_score if tag else 0
            topics_json = json.dumps(tag.topics, ensure_ascii=False) if tag else "[]"
            entities_json = json.dumps(tag.entities, ensure_ascii=False) if tag else "[]"
            takeaway = tag.takeaway if tag else ""
            meta_text = " ".join(
                (tag.topics if tag else []) + (tag.entities if tag else []) + ([takeaway] if takeaway else [])
            )

            cur.execute(
                """
                INSERT INTO docs (
                    id, source, author, published_at, date_str, year,
                    is_original, retweet_by_tk_count, quoted_retweet_by_tk_count,
                    title, body, quoted_author, quoted_at, quoted_id, quoted_body,
                    image_desc, has_images, is_truncated, url, source_url,
                    full_context, value_score, topics_json, entities_json, takeaway
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    doc.id,
                    doc.source,
                    doc.author,
                    doc.published_at,
                    doc.date_str,
                    doc.year,
                    1 if doc.is_original else 0,
                    doc.retweet_by_tk_count,
                    doc.quoted_retweet_by_tk_count,
                    doc.title,
                    doc.body,
                    doc.quoted_author,
                    doc.quoted_at,
                    doc.quoted_id,
                    doc.quoted_body,
                    doc.image_desc,
                    1 if doc.has_images else 0,
                    1 if doc.is_truncated else 0,
                    doc.url,
                    doc.source_url,
                    doc.full_context,
                    value_score,
                    topics_json,
                    entities_json,
                    takeaway,
                ),
            )
            rowid = cur.lastrowid
            cur.execute(
                """
                INSERT INTO docs_fts (rowid, title_tok, body_tok, quoted_tok, image_tok, meta_tok)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    rowid,
                    tokenize_for_fts(doc.title or ""),
                    tokenize_for_fts(doc.body),
                    tokenize_for_fts(doc.quoted_body or ""),
                    tokenize_for_fts(doc.image_desc or ""),
                    tokenize_for_fts(meta_text),
                ),
            )
            count += 1

        cur.execute("INSERT INTO meta_kv(key, value) VALUES ('schema_version', ?)", (SCHEMA_VERSION,))
        cur.execute("INSERT INTO meta_kv(key, value) VALUES ('source_fingerprint', ?)", (fingerprint,))
        cur.execute("INSERT INTO meta_kv(key, value) VALUES ('doc_count', ?)", (str(count),))
        conn.commit()
    finally:
        conn.close()

    os.replace(tmp_db, storage.index_db_path)
    # Clean up stale WAL/SHM sidecars if any existed from an older DB
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(storage.index_db_path) + suffix)
        if sidecar.exists():
            try:
                sidecar.unlink()
            except OSError:
                pass

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    return {
        "rebuilt": True,
        "doc_count": count,
        "elapsed_ms": elapsed_ms,
        "db_path": str(storage.index_db_path),
    }


def ensure_index(storage: KBStorage, force: bool = False) -> dict[str, Any]:
    """Ensure .cache/index.db exists and matches current plain-text source files."""
    if force or not storage.index_db_path.exists():
        return rebuild_index(storage)

    expected_fp = storage.compute_source_fingerprint()
    try:
        conn = sqlite3.connect(str(storage.index_db_path))
        try:
            rows = dict(conn.execute("SELECT key, value FROM meta_kv").fetchall())
        finally:
            conn.close()
        if rows.get("schema_version") == SCHEMA_VERSION and rows.get("source_fingerprint") == expected_fp:
            return {
                "rebuilt": False,
                "doc_count": int(rows.get("doc_count", "0")),
                "db_path": str(storage.index_db_path),
            }
    except sqlite3.Error:
        pass

    return rebuild_index(storage)


def open_readonly_db(storage: KBStorage) -> sqlite3.Connection:
    ensure_index(storage)
    conn = sqlite3.connect(str(storage.index_db_path))
    conn.row_factory = sqlite3.Row
    return conn


def try_load_optional_vectors(storage: KBStorage) -> Optional[tuple[list[str], Any]]:
    """Load optional Tier-2 NumPy float16 embeddings if present and numpy is installed."""
    vec_path = storage.cache_dir / "embeddings.f16.npy"
    ids_path = storage.cache_dir / "embedding_ids.json"
    if not (vec_path.exists() and ids_path.exists()):
        return None
    try:
        import numpy as np  # type: ignore

        ids = json.loads(ids_path.read_text(encoding="utf-8"))
        matrix = np.load(str(vec_path))
        return ids, matrix
    except Exception:
        return None
