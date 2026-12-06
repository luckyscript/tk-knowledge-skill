"""Pluggable data-source adapters for tk-knowledge-skill."""

from .base import SourceAdapter
from .tombkeeper_io import TombkeeperIOAdapter

__all__ = ["SourceAdapter", "TombkeeperIOAdapter"]
