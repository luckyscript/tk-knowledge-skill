"""Abstract base class for pluggable knowledge-base source adapters."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Optional

from ..schema import Document


class SourceAdapter(ABC):
    """Interface for fetching Weibo posts and long-form articles from any source."""

    @abstractmethod
    def fetch_weibo_range(
        self,
        start_date: str,
        end_date: str,
        max_pages: int = 50,
        original_only: bool = False,
    ) -> list[Document]:
        """Fetch Weibo posts in [start_date, end_date] (YYYY-MM-DD)."""

    @abstractmethod
    def fetch_articles(
        self,
        section: str = "wechat",
        max_pages: int = 2,
        fetch_full: bool = True,
        limit: Optional[int] = None,
    ) -> list[Document]:
        """Fetch long-form articles from section ('wechat', 'baidu', 'xfocus')."""
