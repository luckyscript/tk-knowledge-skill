#!/usr/bin/env python3
"""Optional Tier-2 lightweight local semantic embeddings & cosine search.

Design principles:
- Zero external database daemon and zero C extensions (no sqlite-vec/Milvus/Chroma).
- Stores L2-normalized vectors in .cache/ (gitignored, disposable, incrementally updated by doc hash).
- Uses NumPy float16 matrix dot-product when numpy is installed (<10ms for 34k docs),
  and automatically falls back to stdlib array('f') when numpy is absent.
- Supports Alibaba Cloud Bailian (text-embedding-v3 / v4) and OpenAI-compatible /embeddings APIs.
"""

from __future__ import annotations

import argparse
from array import array
import hashlib
from http.client import HTTPException
import json
import math
import os
from pathlib import Path
import sys
import time
from typing import Any, Callable, Optional
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.schema import SKILL_ROOT, Document, TagRecord, resolve_kb_dir
from scripts.storage import KBStorage


def _load_env_file(env_path: Path) -> bool:
    """Load KEY=VALUE pairs from an env file without overriding existing environment variables."""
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

EmbedCallable = Callable[[list[str]], list[list[float]]]

try:
    import numpy as _np  # type: ignore
except ImportError:
    _np = None


def _doc_embed_text(doc: Document, tag: Optional[TagRecord]) -> str:
    parts: list[str] = []
    if doc.title:
        parts.append(doc.title.strip())
    if tag and tag.takeaway:
        parts.append(f"核心提炼：{tag.takeaway.strip()}")
    if tag and tag.topics:
        parts.append(f"主题：{', '.join(tag.topics)}")
    ctx = doc.full_context
    if len(ctx) > 1500:
        ctx = ctx[:1500]
    parts.append(ctx)
    return "\n".join(parts).strip()


def _text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _normalize_vec(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vec))
    if norm <= 1e-12:
        return [0.0] * len(vec)
    return [x / norm for x in vec]


class StdlibEmbeddingClient:
    """Zero-dependency OpenAI-compatible /embeddings HTTP client (Bailian + OpenAI + Ollama)."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        model: Optional[str] = None,
        dimensions: Optional[int] = None,
        timeout: int = 60,
    ) -> None:
        provider = (os.environ.get("TK_EMBED_PROVIDER") or os.environ.get("TK_LLM_PROVIDER") or "").strip().lower()
        is_bailian = provider in ("bailian", "dashscope", "aliyun", "qwen") or (
            not provider and bool(os.environ.get("DASHSCOPE_API_KEY", "").strip())
        )
        self.api_key = (
            api_key
            or os.environ.get("TK_EMBED_API_KEY")
            or os.environ.get("DASHSCOPE_API_KEY")
            or os.environ.get("TK_LLM_API_KEY")
            or os.environ.get("OPENAI_API_KEY")
            or ""
        ).strip()
        default_url = (
            "https://dashscope.aliyuncs.com/compatible-mode/v1"
            if is_bailian
            else (os.environ.get("TK_LLM_BASE_URL") or "https://api.openai.com/v1")
        )
        self.base_url = (base_url or os.environ.get("TK_EMBED_BASE_URL") or default_url).strip().rstrip("/")
        default_model = "text-embedding-v4" if is_bailian else "text-embedding-3-small"
        self.model = (model or os.environ.get("TK_EMBED_MODEL") or default_model).strip()
        dim_env = os.environ.get("TK_EMBED_DIM", "").strip()
        self.dimensions = dimensions if dimensions is not None else (int(dim_env) if dim_env.isdigit() else 512)
        self.timeout = timeout

    def is_configured(self) -> bool:
        return bool(self.api_key)

    def embed_texts(self, texts: list[str], retries: int = 4) -> list[list[float]]:
        if not self.api_key:
            raise RuntimeError(
                "Missing embedding API key. Set TK_EMBED_API_KEY (or DASHSCOPE_API_KEY / OPENAI_API_KEY)."
            )
        if not texts:
            return []
        url = f"{self.base_url}/embeddings"
        payload: dict[str, Any] = {"model": self.model, "input": texts}
        if self.dimensions and self.dimensions > 0:
            payload["dimensions"] = self.dimensions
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
                rows = sorted(body["data"], key=lambda item: item["index"])
                return [_normalize_vec([float(x) for x in item["embedding"]]) for item in rows]
            except HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")
                last_err = RuntimeError(f"Embedding API error {exc.code}: {err_body}")
                if exc.code in (429, 500, 502, 503, 504) and attempt + 1 < retries:
                    time.sleep(2.0 * (2**attempt))
                    continue
                raise last_err from exc
            except (URLError, TimeoutError, HTTPException, OSError) as exc:
                last_err = RuntimeError(f"Embedding network error: {exc}")
                if attempt + 1 < retries:
                    time.sleep(2.0 * (2**attempt))
                    continue
                raise last_err from exc
        assert last_err is not None
        raise last_err


class LocalVectorStore:
    """Compact disposable local vector cache under .cache/."""

    def __init__(self, storage: KBStorage) -> None:
        self.storage = storage
        self.meta_path = storage.cache_dir / "embedding_meta.json"
        self.npy_path = storage.cache_dir / "embeddings.f16.npy"
        self.bin_path = storage.cache_dir / "embeddings.f32.bin"

    def exists(self) -> bool:
        return self.meta_path.exists() and (self.npy_path.exists() or self.bin_path.exists())

    def load(self) -> Optional[tuple[dict[str, Any], Any]]:
        if not self.exists():
            return None
        meta = json.loads(self.meta_path.read_text(encoding="utf-8"))
        dim = int(meta.get("dimensions", 0))
        ids = meta.get("ids", [])
        if not ids or dim <= 0:
            return None

        if _np is not None and self.npy_path.exists():
            matrix = _np.load(str(self.npy_path))
            return meta, matrix

        if self.bin_path.exists():
            flat = array("f")
            flat.frombytes(self.bin_path.read_bytes())
            if _np is not None:
                matrix = _np.array(flat, dtype=_np.float32).reshape((len(ids), dim))
                return meta, matrix
            rows = [list(flat[i * dim : (i + 1) * dim]) for i in range(len(ids))]
            return meta, rows

        if self.npy_path.exists() and _np is None:
            return None
        return None

    def save(self, model: str, dimensions: int, ids: list[str], hashes: dict[str, str], vectors: list[list[float]]) -> None:
        self.storage.ensure_dirs()
        meta = {
            "model": model,
            "dimensions": dimensions,
            "count": len(ids),
            "ids": ids,
            "doc_hashes": hashes,
        }
        if _np is not None:
            mat = _np.array(vectors, dtype=_np.float16)
            tmp_npy = self.storage.cache_dir / "embeddings.f16.tmp.npy"
            _np.save(str(tmp_npy), mat)
            os.replace(tmp_npy, self.npy_path)
            if self.bin_path.exists():
                try:
                    self.bin_path.unlink()
                except OSError:
                    pass
        else:
            flat = array("f")
            for v in vectors:
                flat.extend(v)
            tmp_bin = self.storage.cache_dir / "embeddings.f32.tmp.bin"
            tmp_bin.write_bytes(flat.tobytes())
            os.replace(tmp_bin, self.bin_path)
        tmp_meta = self.storage.cache_dir / "embedding_meta.tmp.json"
        tmp_meta.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_meta, self.meta_path)

    def build_incremental(
        self,
        embed_fn: EmbedCallable,
        model: str,
        dimensions: int,
        min_score: int = 3,
        batch_size: int = 10,
        dry_run: bool = False,
        checkpoint_every: int = 50,
    ) -> dict[str, Any]:
        """Incrementally embed eligible documents, reusing unchanged cached vectors."""
        all_docs = list(self.storage.iter_documents())
        tags = self.storage.load_all_tags()

        eligible: list[tuple[str, str, str]] = []  # (id, hash, text)
        for doc in sorted(all_docs, key=lambda d: (d.published_at, d.id)):
            tag = tags.get(doc.id)
            score = tag.value_score if tag else 0
            is_article = doc.source != "weibo"
            if min_score <= 0 or score >= min_score or (is_article and score == 0):
                txt = _doc_embed_text(doc, tag)
                eligible.append((doc.id, _text_hash(txt), txt))

        existing_vecs: dict[str, list[float]] = {}
        existing_hashes: dict[str, str] = {}
        loaded = self.load()
        if loaded is not None:
            old_meta, old_mat = loaded
            if old_meta.get("model") == model and int(old_meta.get("dimensions", 0)) == dimensions:
                existing_hashes = dict(old_meta.get("doc_hashes", {}))
                old_ids = old_meta.get("ids", [])
                for idx, oid in enumerate(old_ids):
                    row = old_mat[idx]
                    existing_vecs[oid] = [float(x) for x in (row.tolist() if hasattr(row, "tolist") else row)]

        to_embed: list[tuple[str, str, str]] = []
        for doc_id, h, txt in eligible:
            if existing_hashes.get(doc_id) != h or doc_id not in existing_vecs:
                to_embed.append((doc_id, h, txt))

        if dry_run:
            return {
                "dry_run": True,
                "eligible_docs": len(eligible),
                "reused_cached": len(eligible) - len(to_embed),
                "to_embed": len(to_embed),
                "batches": (len(to_embed) + batch_size - 1) // batch_size if to_embed else 0,
                "model": model,
                "dimensions": dimensions,
                "numpy_enabled": _np is not None,
            }

        def _flush_snapshot() -> tuple[int, int]:
            snap_ids: list[str] = []
            snap_vecs: list[list[float]] = []
            snap_hashes: dict[str, str] = {}
            dim_out = dimensions
            for doc_id, h, _ in eligible:
                if doc_id in existing_vecs:
                    vec = existing_vecs[doc_id]
                    dim_out = len(vec)
                    snap_ids.append(doc_id)
                    snap_vecs.append(vec)
                    snap_hashes[doc_id] = h
            if snap_ids:
                self.save(model=model, dimensions=dim_out, ids=snap_ids, hashes=snap_hashes, vectors=snap_vecs)
            return len(snap_ids), dim_out

        total_batches = (len(to_embed) + batch_size - 1) // batch_size if to_embed else 0
        for b_idx, i in enumerate(range(0, len(to_embed), batch_size), 1):
            batch = to_embed[i : i + batch_size]
            vecs = embed_fn([t[2] for t in batch])
            for (doc_id, h, _), v in zip(batch, vecs):
                existing_vecs[doc_id] = _normalize_vec(v)
                existing_hashes[doc_id] = h
            if checkpoint_every > 0 and b_idx % checkpoint_every == 0 and b_idx < total_batches:
                saved_cnt, _ = _flush_snapshot()
                print(
                    f"[embed] Checkpoint saved at batch {b_idx}/{total_batches} ({saved_cnt}/{len(eligible)} docs)",
                    flush=True,
                )

        total_indexed, actual_dim = _flush_snapshot()

        return {
            "dry_run": False,
            "eligible_docs": len(eligible),
            "reused_cached": len(eligible) - len(to_embed),
            "newly_embedded": len(to_embed),
            "total_indexed": total_indexed,
            "dimensions": actual_dim,
            "model": model,
            "numpy_enabled": _np is not None,
        }

    def search(self, query_vec: list[float], top_k: int = 40) -> list[tuple[str, float]]:
        """Return [(doc_id, cosine_similarity), ...] sorted descending."""
        loaded = self.load()
        if loaded is None:
            return []
        meta, mat = loaded
        ids: list[str] = meta["ids"]
        q = _normalize_vec(query_vec)

        if _np is not None and hasattr(mat, "shape"):
            q_arr = _np.array(q, dtype=_np.float32)
            if mat.shape[1] != q_arr.shape[0]:
                return []
            scores = mat.astype(_np.float32) @ q_arr
            k = min(top_k, len(ids))
            top_idx = _np.argsort(scores)[::-1][:k]
            return [(ids[int(i)], float(scores[int(i)])) for i in top_idx]

        # Pure-stdlib fallback
        scored: list[tuple[str, float]] = []
        for doc_id, row in zip(ids, mat):
            if len(row) != len(q):
                continue
            sim = sum(a * b for a, b in zip(row, q))
            scored.append((doc_id, sim))
        scored.sort(key=lambda pair: pair[1], reverse=True)
        return scored[:top_k]


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Build incremental Tier-2 semantic vector cache for tk-knowledge-skill.")
    parser.add_argument("--kb-dir", help="Knowledge base directory")
    parser.add_argument("--env-file", help="Optional env file path (default: auto-loads .env.mcp then .env if present)")
    parser.add_argument("--min-score", type=int, default=3, help="Minimum value_score to embed (0 = embed all)")
    parser.add_argument("--batch-size", type=int, default=10, help="Texts per embedding API call")
    parser.add_argument("--checkpoint-every", type=int, default=50, help="Flush vector cache every N batches (0 = end only)")
    parser.add_argument("--dry-run", action="store_true", help="Estimate embedding work without API calls")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    if args.env_file:
        _load_env_file(Path(args.env_file).expanduser().resolve())
    else:
        _load_env_file(SKILL_ROOT / ".env.mcp")
        _load_env_file(SKILL_ROOT / ".env")
    storage = KBStorage(resolve_kb_dir(args.kb_dir))
    client = StdlibEmbeddingClient()
    store = LocalVectorStore(storage)
    res = store.build_incremental(
        embed_fn=client.embed_texts,
        model=client.model,
        dimensions=client.dimensions,
        min_score=args.min_score,
        batch_size=args.batch_size,
        dry_run=args.dry_run,
        checkpoint_every=args.checkpoint_every,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
