"""Core data models and KB directory resolution for tk-knowledge-skill."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone, timedelta
import os
from pathlib import Path
from typing import Any, Optional

CST = timezone(timedelta(hours=8))
SKILL_ROOT = Path(__file__).resolve().parent.parent


def now_iso() -> str:
    return datetime.now(CST).isoformat(timespec="seconds")


def resolve_kb_dir(explicit: Optional[str] = None) -> Path:
    """Resolve the knowledge-base root directory.

    Priority:
      1. Explicit CLI flag (--kb-dir)
      2. TK_KB_DIR environment variable
      3. Repo-local ./kb if it already exists next to SKILL.md
      4. Default shared user directory ~/.tk-kb
    """
    if explicit:
        return Path(explicit).expanduser().resolve()
    env_dir = os.environ.get("TK_KB_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    local_kb = SKILL_ROOT / "kb"
    if local_kb.exists():
        return local_kb.resolve()
    return (Path.home() / ".tk-kb").resolve()


@dataclass
class Document:
    """Normalized plain-text Source-of-Truth record for a Weibo post or article."""

    id: str  # e.g. "weibo:5373158047613798" or "wechat:1Yx2n7NpIgz"
    source: str  # "weibo" | "wechat" | "baidu" | "xfocus"
    published_at: str  # "YYYY-MM-DD HH:MM" or "YYYY-MM-DD"
    body: str
    url: str  # canonical tombkeeper.io URL
    author: str = "tombkeeper"
    is_original: bool = True
    retweet_by_tk_count: int = 0
    title: Optional[str] = None
    quoted_author: Optional[str] = None
    quoted_at: Optional[str] = None
    quoted_id: Optional[str] = None
    quoted_body: Optional[str] = None
    quoted_retweet_by_tk_count: int = 0
    image_desc: Optional[str] = None
    has_images: bool = False
    is_truncated: bool = False
    source_url: Optional[str] = None
    fetched_at: str = field(default_factory=now_iso)

    @property
    def raw_id(self) -> str:
        return self.id.split(":", 1)[1] if ":" in self.id else self.id

    @property
    def date_str(self) -> str:
        return (self.published_at or "1970-01-01")[:10]

    @property
    def year_month(self) -> str:
        return (self.published_at or "1970-01")[:7]

    @property
    def year(self) -> str:
        return (self.published_at or "1970")[:4]

    @property
    def full_context(self) -> str:
        """Assemble full canonical context combining title, body, quoted post, and image desc."""
        parts: list[str] = []
        if self.title:
            parts.append(f"标题：{self.title}")
        if self.body:
            parts.append(self.body.strip())
        if self.quoted_body:
            q_header = "转发原博"
            meta = [x for x in [self.quoted_author, self.quoted_at] if x]
            if meta:
                q_header += f"（{' / '.join(meta)}）"
            parts.append(f"{q_header}：\n{self.quoted_body.strip()}")
        if self.image_desc:
            parts.append(f"配图描述：\n{self.image_desc.strip()}")
        return "\n\n".join(parts).strip()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Document":
        valid = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {k: v for k, v in data.items() if k in valid}
        return cls(**filtered)


@dataclass
class TagRecord:
    """Stage-1 LLM triage and metadata annotation record (stored separately from raw)."""

    id: str
    value_score: int  # 1 (noise) .. 5 (core insight)
    topics: list[str] = field(default_factory=list)
    entities: list[str] = field(default_factory=list)
    takeaway: str = ""
    model: str = ""
    tagged_at: str = field(default_factory=now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TagRecord":
        valid = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {k: v for k, v in data.items() if k in valid}
        return cls(**filtered)


def merge_documents(existing: Document, incoming: Document) -> Document:
    """Merge an incoming document into an existing one without losing richer details."""
    merged = Document.from_dict(existing.to_dict())

    # Prefer non-truncated or longer body
    if incoming.body and (
        (existing.is_truncated and not incoming.is_truncated)
        or (existing.is_truncated == incoming.is_truncated and len(incoming.body) >= len(existing.body))
    ):
        merged.body = incoming.body
        merged.is_truncated = incoming.is_truncated

    # Preserve richer quoted body
    if incoming.quoted_body and (
        not existing.quoted_body or len(incoming.quoted_body) > len(existing.quoted_body)
    ):
        merged.quoted_body = incoming.quoted_body
        merged.quoted_author = incoming.quoted_author or existing.quoted_author
        merged.quoted_at = incoming.quoted_at or existing.quoted_at
        merged.quoted_id = incoming.quoted_id or existing.quoted_id

    # Preserve richer image_desc
    if incoming.image_desc and (
        not existing.image_desc or len(incoming.image_desc) > len(existing.image_desc)
    ):
        merged.image_desc = incoming.image_desc

    merged.has_images = existing.has_images or incoming.has_images or bool(merged.image_desc)
    merged.retweet_by_tk_count = max(existing.retweet_by_tk_count, incoming.retweet_by_tk_count)
    merged.quoted_retweet_by_tk_count = max(
        existing.quoted_retweet_by_tk_count, incoming.quoted_retweet_by_tk_count
    )
    merged.title = incoming.title or existing.title
    merged.source_url = incoming.source_url or existing.source_url
    merged.url = incoming.url or existing.url
    merged.author = incoming.author or existing.author
    merged.is_original = incoming.is_original if incoming.quoted_body is None else False
    if merged.to_dict() != existing.to_dict():
        merged.fetched_at = incoming.fetched_at
    return merged
