#!/usr/bin/env python3
"""Dual-mode MCP Server (stdio + Streamable HTTP) for tk-knowledge-skill.

Exposes the 23-year tombkeeper knowledge base (17,493+ docs, 13 distilled topic dossiers,
24 yearly highlight archives, SQLite FTS5 full-text search) to any MCP-compatible AI client
(Antigravity, Claude Desktop/Code, Cursor, Cherry Studio, Dify, etc.).

Pure read-only retrieval service: requires NO LLM API key (zero token cost).

Modes:
  1. Local stdio (Claude Desktop / Cursor / Antigravity):
     python3 scripts/mcp_server.py --transport stdio

  2. Remote Streamable HTTP behind Nginx / 1Panel / Baota / Caddy:
     TK_MCP_TOKEN="your-secret" python3 scripts/mcp_server.py \
       --transport streamable-http --host 127.0.0.1 --port 8765

Endpoints in Streamable HTTP mode:
  - POST/GET/DELETE /mcp       : MCP Streamable HTTP endpoint (Authorization: Bearer <TK_MCP_TOKEN>)
  - GET             /healthz   : Lightweight health & KB coverage probe (no auth)
  - POST            /admin/refresh : git pull --ff-only + atomic FTS5 index rebuild
                                     (Authorization: Bearer <TK_MCP_ADMIN_TOKEN>)
"""

from __future__ import annotations

import argparse
from contextlib import asynccontextmanager
import hmac
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from typing import Any, Optional

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.embeddings import LocalVectorStore, StdlibEmbeddingClient
from scripts.indexer import ensure_index
from scripts.prompts import TOPIC_TAXONOMY, topic_to_slug
from scripts.query import get_stats, search_docs, show_doc, timeline_docs
from scripts.schema import SKILL_ROOT, resolve_kb_dir
from scripts.storage import KBStorage

_REFRESH_LOCK = threading.Lock()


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


def _parse_tokens(raw: str) -> list[str]:
    """Support single token or comma-separated multiple client tokens."""
    return [tok.strip() for tok in (raw or "").split(",") if tok.strip()]


def _extract_bearer_token(auth_header: str) -> str:
    if not auth_header:
        return ""
    parts = auth_header.strip().split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return ""


def verify_bearer_token(auth_header: str, valid_tokens: list[str]) -> bool:
    """Timing-safe Bearer token verification."""
    provided = _extract_bearer_token(auth_header)
    if not provided or not valid_tokens:
        return False
    return any(hmac.compare_digest(provided, tok) for tok in valid_tokens)


# ---------------------------------------------------------------------------
# Pure KB Service Layer (unit-testable without requiring mcp SDK installed)
# ---------------------------------------------------------------------------


class TKKnowledgeService:
    """Read-only knowledge base facade backed by KBStorage + SQLite FTS5."""

    def __init__(self, kb_dir: Optional[str | Path] = None) -> None:
        self.storage = KBStorage(resolve_kb_dir(str(kb_dir) if kb_dir else None))
        self.repo_root = (
            self.storage.root if (self.storage.root / ".git").exists() else self.storage.root.parent
        )

    def stats(self) -> dict[str, Any]:
        data = get_stats(self.storage)
        archives = (
            sorted(p.stem for p in self.storage.archive_dir.glob("*.md"))
            if self.storage.archive_dir.exists()
            else []
        )
        data["yearly_archive_years"] = archives
        data["topic_slugs"] = {name: slug for name, slug in TOPIC_TAXONOMY.items()}
        return data

    def search(
        self,
        query: str,
        source: str = "all",
        topic: Optional[str] = None,
        year: Optional[str] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        original_only: bool = False,
        min_score: int = 0,
        limit: int = 10,
    ) -> dict[str, Any]:
        capped_limit = max(1, min(int(limit), 50))
        d_from = date_from
        d_to = date_to
        if year and year.strip().isdigit() and len(year.strip()) == 4:
            y = year.strip()
            d_from = d_from or f"{y}-01-01"
            d_to = d_to or f"{y}-12-31"
        return search_docs(
            storage=self.storage,
            query=query,
            date_from=d_from,
            date_to=d_to,
            source=source or "all",
            original_only=bool(original_only),
            min_score=max(0, int(min_score)),
            topic=topic or None,
            limit=capped_limit,
            semantic="auto",
        )

    def timeline(
        self,
        query: str,
        topic: Optional[str] = None,
        per_year: int = 3,
        min_score: int = 0,
    ) -> dict[str, Any]:
        return timeline_docs(
            storage=self.storage,
            query=query,
            topic=topic or None,
            per_year=max(1, min(int(per_year), 10)),
            min_score=max(0, int(min_score)),
        )

    def get_doc(self, doc_id: str) -> dict[str, Any]:
        doc = show_doc(self.storage, doc_id.strip())
        if not doc:
            return {"found": False, "doc_id": doc_id, "error": f"Document not found: {doc_id}"}
        return {"found": True, "document": doc}

    def read_index(self) -> str:
        path = self.storage.distilled_dir / "INDEX.md"
        if not path.exists():
            return "INDEX.md not found. Run `python3 scripts/distill.py --mode index-only` first."
        return path.read_text(encoding="utf-8")

    def list_topics(self) -> list[dict[str, str]]:
        reverse_names = {slug: name for name, slug in TOPIC_TAXONOMY.items()}
        items: list[dict[str, str]] = []
        if self.storage.topics_dir.exists():
            for path in sorted(self.storage.topics_dir.glob("*.md")):
                slug = path.stem
                items.append(
                    {
                        "slug": slug,
                        "name": reverse_names.get(slug, slug),
                        "uri": f"tk://topic/{slug}",
                    }
                )
        return items

    def resolve_topic_path(self, topic_or_slug: str) -> Optional[Path]:
        raw = topic_or_slug.strip().removesuffix(".md")
        if not raw or "/" in raw or "\\" in raw or ".." in raw:
            return None
        direct = self.storage.topics_dir / f"{raw}.md"
        if direct.exists():
            return direct
        mapped_slug = topic_to_slug(raw)
        mapped = self.storage.topics_dir / f"{mapped_slug}.md"
        if mapped.exists():
            return mapped
        # Partial Chinese substring match convenience
        for name, slug in TOPIC_TAXONOMY.items():
            if raw in name:
                cand = self.storage.topics_dir / f"{slug}.md"
                if cand.exists():
                    return cand
        return None

    def read_topic(self, topic_or_slug: str) -> str:
        if topic_or_slug.strip().lower() in ("", "list", "all"):
            lines = ["# 可用蒸馏专题列表", ""]
            for t in self.list_topics():
                lines.append(f"- `{t['slug']}` — {t['name']} (`{t['uri']}`)")
            return "\n".join(lines)
        path = self.resolve_topic_path(topic_or_slug)
        if not path:
            avail = ", ".join(t["slug"] for t in self.list_topics())
            return f"Topic not found: `{topic_or_slug}`. Available slugs: {avail}"
        return path.read_text(encoding="utf-8")

    def list_archives(self) -> list[str]:
        if not self.storage.archive_dir.exists():
            return []
        return sorted(p.stem for p in self.storage.archive_dir.glob("*.md"))

    def read_archive(self, year: str) -> str:
        clean = str(year).strip().removesuffix(".md")
        if clean.lower() in ("", "list", "all"):
            years = self.list_archives()
            return "可用年度精华编年史：" + ", ".join(years)
        if not (clean.isdigit() and len(clean) == 4):
            return f"Invalid year `{year}`. Expected 4-digit year (e.g. 2024) or `list`."
        path = self.storage.archive_dir / f"{clean}.md"
        if not path.exists():
            years = self.list_archives()
            return f"Archive for year `{clean}` not found. Available years: {', '.join(years)}"
        return path.read_text(encoding="utf-8")

    def refresh(self, git_pull: bool = True) -> dict[str, Any]:
        """Thread-safe git pull --ff-only + atomic FTS5 index rebuild + optional incremental embeddings."""
        with _REFRESH_LOCK:
            git_info: dict[str, Any] = {"attempted": False}
            if git_pull and (self.repo_root / ".git").exists():
                git_info["attempted"] = True
                try:
                    proc = subprocess.run(
                        ["git", "-C", str(self.repo_root), "pull", "--ff-only"],
                        capture_output=True,
                        text=True,
                        timeout=60,
                        check=False,
                    )
                    git_info["ok"] = proc.returncode == 0
                    git_info["output"] = (proc.stdout or proc.stderr).strip()
                except Exception as exc:
                    git_info["ok"] = False
                    git_info["error"] = str(exc)

            idx = ensure_index(self.storage)

            # Incrementally embed newly arrived docs when an initial vector cache & embedding key exist
            embed_info: dict[str, Any] = {"attempted": False}
            embed_client = StdlibEmbeddingClient()
            vec_store = LocalVectorStore(self.storage)
            if embed_client.is_configured() and vec_store.exists():
                embed_info["attempted"] = True
                min_score_raw = os.environ.get("TK_EMBED_MIN_SCORE", "3").strip()
                min_score = int(min_score_raw) if min_score_raw.isdigit() else 3
                try:
                    embed_res = vec_store.build_incremental(
                        embed_fn=embed_client.embed_texts,
                        model=embed_client.model,
                        dimensions=embed_client.dimensions,
                        min_score=min_score,
                        batch_size=10,
                        dry_run=False,
                        checkpoint_every=50,
                    )
                    embed_info["ok"] = True
                    embed_info["newly_embedded"] = embed_res.get("newly_embedded", 0)
                    embed_info["total_indexed"] = embed_res.get("total_indexed", 0)
                except Exception as exc:
                    embed_info["ok"] = False
                    embed_info["error"] = str(exc)

            st = get_stats(self.storage)
            return {
                "ok": git_info.get("ok", True),
                "git": git_info,
                "index": idx,
                "embeddings": embed_info,
                "total_docs": st["total_docs"],
                "tagged_docs": st["tagged_docs"],
                "semantic_cache_available": st["semantic_cache_available"],
                "latest_published_at": st["latest_published_at"],
            }


# ---------------------------------------------------------------------------
# FastMCP Server & ASGI App Wiring
# ---------------------------------------------------------------------------


def build_mcp_server(service: TKKnowledgeService) -> Any:
    """Create a FastMCP instance exposing all Tools, Resources, and Prompts."""
    try:
        from mcp.server.fastmcp import FastMCP
    except ImportError as exc:
        raise RuntimeError(
            "The `mcp` package is required to run mcp_server.py. "
            "Install it in a virtualenv with: pip install -r requirements-mcp.txt"
        ) from exc

    kwargs: dict[str, Any] = {
        "name": "tk-knowledge-base",
        "instructions": (
            "tombkeeper (TK / @tombkeeper) 23-year AI knowledge base (2003-2026, 17,493+ docs). "
            "For macro viewpoints or mental models, start with tk_read_index / tk_read_topic; "
            "for exact quotes, historical details, or stance evolution, use tk_search / tk_timeline / tk_get_doc. "
            "Always cite date, doc_id, and source URL (weibo.com/detail/... for Weibo)."
        ),
        "stateless_http": True,
        "json_response": True,
        "streamable_http_path": "/mcp",
    }

    # Disable strict localhost-only DNS rebinding rejection when running behind Nginx/1Panel/Caddy
    try:
        from mcp.server.transport_security import TransportSecuritySettings

        allowed_hosts_env = os.environ.get("TK_MCP_ALLOWED_HOSTS", "").strip()
        if allowed_hosts_env:
            hosts = [h.strip() for h in allowed_hosts_env.split(",") if h.strip()]
            kwargs["transport_security"] = TransportSecuritySettings(
                enable_dns_rebinding_protection=True,
                allowed_hosts=hosts,
            )
        else:
            kwargs["transport_security"] = TransportSecuritySettings(
                enable_dns_rebinding_protection=False,
            )
    except Exception:
        pass

    try:
        mcp = FastMCP(**kwargs)
    except TypeError:
        # Fallback for older mcp SDK versions that don't accept all kwargs
        kwargs.pop("transport_security", None)
        mcp = FastMCP(**kwargs)

    @mcp.tool()
    def tk_search(
        query: str,
        source: str = "all",
        topic: Optional[str] = None,
        year: Optional[str] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        original_only: bool = False,
        min_score: int = 0,
        limit: int = 10,
    ) -> str:
        """Search tombkeeper's 23-year knowledge base (Weibo, WeChat, Baidu Space, XFocus) with SQLite FTS5.

        Args:
            query: Keywords or phrase to search (supports Chinese & English). Empty string returns latest matching filters.
            source: Filter by source: "all", "weibo", "wechat", "baidu", or "xfocus".
            topic: Optional topic filter (e.g. "网络安全与漏洞研究", "AI与大模型", "思维模型与认知").
            year: Optional 4-digit year shorthand (e.g. "2014", "2026").
            date_from: Optional start date (YYYY-MM-DD).
            date_to: Optional end date (YYYY-MM-DD).
            original_only: Set true to exclude reposts and return only original posts/articles.
            min_score: Minimum quality value_score (0-5).
            limit: Max results to return (1-50, default 10).
        """
        res = service.search(
            query=query,
            source=source,
            topic=topic,
            year=year,
            date_from=date_from,
            date_to=date_to,
            original_only=original_only,
            min_score=min_score,
            limit=limit,
        )
        return json.dumps(res, ensure_ascii=False, indent=2)

    @mcp.tool()
    def tk_timeline(
        query: str,
        topic: Optional[str] = None,
        per_year: int = 3,
        min_score: int = 0,
    ) -> str:
        """Trace how tombkeeper's viewpoints on a topic evolved chronologically across 2003-2026.

        Args:
            query: Topic or keyword to trace across years (e.g. "比特币", "漏洞", "AI", "教育").
            topic: Optional controlled topic name filter.
            per_year: Top highlights per year (1-10, default 3).
            min_score: Minimum value_score (0-5).
        """
        res = service.timeline(query=query, topic=topic, per_year=per_year, min_score=min_score)
        return json.dumps(res, ensure_ascii=False, indent=2)

    @mcp.tool()
    def tk_get_doc(doc_id: str) -> str:
        """Retrieve the full original text, quoted post, image descriptions, tags, and source URL of a single document.

        Args:
            doc_id: Document ID such as "weibo:3684773652218843", "wechat:1Yx2n7NpIgz", "baidu:...", or raw numeric ID.
        """
        res = service.get_doc(doc_id)
        return json.dumps(res, ensure_ascii=False, indent=2)

    @mcp.tool()
    def tk_read_index() -> str:
        """Read the Tier-0 master index (INDEX.md) listing all 13 distilled 23-year topic dossiers and 24 yearly archives."""
        return service.read_index()

    @mcp.tool()
    def tk_read_topic(topic_or_slug: str = "list") -> str:
        """Read one of the 13 distilled 23-year panoramic topic dossiers (or pass "list" to list all slugs).

        Args:
            topic_or_slug: Topic slug (e.g. "security-research", "mental-models", "ai-llm", "learning-growth"),
                Chinese topic name (e.g. "网络安全与漏洞研究"), or "list".
        """
        return service.read_topic(topic_or_slug)

    @mcp.tool()
    def tk_read_archive(year: str = "list") -> str:
        """Read a yearly highlight almanac (2003-2026) containing curated high-value posts for that year.

        Args:
            year: 4-digit year ("2003" to "2026") or "list" to show available years.
        """
        return service.read_archive(year)

    @mcp.tool()
    def tk_stats() -> str:
        """Return knowledge base statistics: total docs, source breakdown, date span, top topics, and freshness."""
        return json.dumps(service.stats(), ensure_ascii=False, indent=2)

    @mcp.resource("tk://index")
    def res_index() -> str:
        """Master index of the tombkeeper knowledge base."""
        return service.read_index()

    @mcp.resource("tk://topic/{slug}")
    def res_topic(slug: str) -> str:
        """Distilled 23-year topic dossier by slug."""
        return service.read_topic(slug)

    @mcp.resource("tk://archive/{year}")
    def res_archive(year: str) -> str:
        """Yearly highlight almanac (2003-2026)."""
        return service.read_archive(year)

    @mcp.prompt()
    def tk_analyze(question: str) -> str:
        """Analyze a question using tombkeeper's 23-year mental models and primary citations."""
        return (
            f"请借助 tombkeeper 知识库分析以下问题：{question}\n\n"
            "执行步骤：\n"
            "1. 先调用 `tk_read_index` 定位最相关的蒸馏专题，并调用 `tk_read_topic` 提炼 TK 的核心第一性原理与思维框架。\n"
            "2. 再调用 `tk_search` 或 `tk_timeline` 检索具体原话与不同时期的观点演变，必要时用 `tk_get_doc` 核实全文。\n"
            "3. 输出结构化回答：先给出基于 TK 思维框架的直接分析，再列出关键历史依据（务必附上日期、`doc_id` 与原文链接），"
            "明确区分「TK 原话/明确观点」与「基于其框架的推演」。"
        )

    return mcp


def build_http_app(
    service: TKKnowledgeService,
    mcp_tokens: list[str],
    admin_tokens: list[str],
    allow_insecure_no_auth: bool = False,
    sync_interval_minutes: int = 0,
) -> Any:
    """Build the production Starlette/ASGI app wrapping FastMCP Streamable HTTP with Bearer auth & admin endpoints."""
    import asyncio

    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import JSONResponse
    from starlette.routing import Mount, Route

    if not mcp_tokens and not allow_insecure_no_auth:
        raise RuntimeError(
            "Refusing to start HTTP MCP server without authentication. "
            "Set TK_MCP_TOKEN (or pass --allow-insecure-no-auth for local testing only)."
        )

    mcp = build_mcp_server(service)
    mcp_asgi = mcp.streamable_http_app()
    effective_admin_tokens = admin_tokens or mcp_tokens

    class BearerAuthASGI:
        def __init__(self, inner_app: Any) -> None:
            self.inner_app = inner_app

        async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
            if scope["type"] == "http" and not allow_insecure_no_auth:
                headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
                auth_header = headers.get("authorization", "")
                if not verify_bearer_token(auth_header, mcp_tokens):
                    resp = JSONResponse(
                        {"error": "unauthorized", "detail": "Valid Authorization: Bearer <token> required"},
                        status_code=401,
                        headers={"WWW-Authenticate": "Bearer"},
                    )
                    await resp(scope, receive, send)
                    return
            await self.inner_app(scope, receive, send)

    async def healthz(request: Request) -> JSONResponse:
        st = await asyncio.to_thread(service.stats)
        return JSONResponse(
            {
                "status": "ok",
                "total_docs": st["total_docs"],
                "tagged_docs": st["tagged_docs"],
                "semantic_cache_available": st["semantic_cache_available"],
                "earliest_published_at": st["earliest_published_at"],
                "latest_published_at": st["latest_published_at"],
                "freshness": st["freshness"],
            }
        )

    async def admin_refresh(request: Request) -> JSONResponse:
        if not allow_insecure_no_auth:
            auth_header = request.headers.get("authorization", "")
            if not verify_bearer_token(auth_header, effective_admin_tokens):
                return JSONResponse(
                    {"error": "unauthorized", "detail": "Valid admin Bearer token required"},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
        result = await asyncio.to_thread(service.refresh, True)
        status_code = 200 if result.get("ok") else 500
        return JSONResponse(result, status_code=status_code)

    @asynccontextmanager
    async def lifespan(app: Starlette):
        # Warm up FTS5 index at startup so first MCP query is instant
        await asyncio.to_thread(ensure_index, service.storage)
        bg_task: Optional[asyncio.Task[Any]] = None

        async def _periodic_sync() -> None:
            while True:
                await asyncio.sleep(sync_interval_minutes * 60)
                try:
                    await asyncio.to_thread(service.refresh, True)
                except Exception as exc:
                    print(f"[tk-mcp] periodic sync error: {exc}", file=sys.stderr, flush=True)

        if sync_interval_minutes > 0:
            bg_task = asyncio.create_task(_periodic_sync())

        # Enter FastMCP's session manager lifespan if present
        session_mgr = getattr(mcp, "session_manager", None)
        if session_mgr is not None:
            async with session_mgr.run():
                try:
                    yield
                finally:
                    if bg_task:
                        bg_task.cancel()
        else:
            try:
                yield
            finally:
                if bg_task:
                    bg_task.cancel()

    routes = [
        Route("/healthz", healthz, methods=["GET"]),
        Route("/admin/refresh", admin_refresh, methods=["POST"]),
        Mount("/", app=BearerAuthASGI(mcp_asgi)),
    ]
    return Starlette(routes=routes, lifespan=lifespan)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Dual-mode MCP server (stdio + Streamable HTTP) for tk-knowledge-skill.")
    parser.add_argument("--kb-dir", help="Knowledge base directory (default: TK_KB_DIR or <repo>/kb)")
    parser.add_argument("--env-file", help="Optional env file path (default: auto-loads .env.mcp then .env if present)")
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http"],
        default=os.environ.get("TK_MCP_TRANSPORT", "stdio"),
        help="Transport protocol (default: stdio)",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("TK_MCP_HOST", "127.0.0.1"),
        help="Bind host for streamable-http (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("TK_MCP_PORT", "8765")),
        help="Bind port for streamable-http (default: 8765)",
    )
    parser.add_argument(
        "--sync-interval-minutes",
        type=int,
        default=int(os.environ.get("TK_MCP_SYNC_INTERVAL_MINUTES", "0")),
        help="Optional periodic git pull + index refresh interval in minutes (0 = webhook only)",
    )
    parser.add_argument(
        "--allow-insecure-no-auth",
        action="store_true",
        help="Disable Bearer auth in HTTP mode (ONLY for local loopback testing)",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.env_file:
        _load_env_file(Path(args.env_file).expanduser().resolve())
    else:
        _load_env_file(SKILL_ROOT / ".env.mcp")
        _load_env_file(SKILL_ROOT / ".env")

    service = TKKnowledgeService(args.kb_dir)

    if args.transport == "stdio":
        ensure_index(service.storage)
        mcp = build_mcp_server(service)
        mcp.run(transport="stdio")
        return 0

    import uvicorn

    mcp_tokens = _parse_tokens(os.environ.get("TK_MCP_TOKEN", ""))
    admin_tokens = _parse_tokens(os.environ.get("TK_MCP_ADMIN_TOKEN", ""))
    allow_insecure = args.allow_insecure_no_auth or (
        os.environ.get("TK_MCP_ALLOW_INSECURE_NO_AUTH", "").strip().lower() in ("1", "true", "yes")
    )

    app = build_http_app(
        service=service,
        mcp_tokens=mcp_tokens,
        admin_tokens=admin_tokens,
        allow_insecure_no_auth=allow_insecure,
        sync_interval_minutes=max(0, args.sync_interval_minutes),
    )

    print(
        f"[tk-mcp] Serving Streamable HTTP on http://{args.host}:{args.port}/mcp "
        f"(kb={service.storage.root}, auth={'OFF' if allow_insecure else 'Bearer'})",
        flush=True,
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
