"""Zero-dependency SSR HTML adapter for https://tombkeeper.io/.

Uses only Python standard library (urllib + html.parser) so the entire Skill runs
anywhere without pip install. Respects robots.txt (never crawls /weibo/ detail pages
by default) and enforces polite rate limiting between requests.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from http.client import HTTPException
from html.parser import HTMLParser
import json
import random
import re
import time
from typing import Any, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urljoin, urlparse
from urllib.request import Request, urlopen

from ..schema import Document, now_iso
from .base import SourceAdapter

BASE_URL = "https://tombkeeper.io"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_VOID_TAGS = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
)
_DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:\s+\d{2}:\d{2})?$")
_RETWEET_RE = re.compile(r"被tk转发\s*(\d+)\s*次")
_WEIBO_ID_RE = re.compile(r"/weibo/([A-Za-z0-9]+)")
_WEIBO_DETAIL_RE = re.compile(r"weibo\.com/detail/([A-Za-z0-9]+)")
_ARTICLE_PATH_RE = re.compile(r"^/(wechat|baidu|xfocus)/([^/?#]+)")
_NEXT_F_PUSH_RE = re.compile(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)')
_RSC_HEADER_RE = re.compile(r"^([0-9a-fA-F]+):(.*)$")
_RSC_TEXT_CHUNK_RE = re.compile(r"^T([0-9a-fA-F]+),(.*)$", re.S)


def _parse_rsc_flight_rows(stream: str) -> dict[str, Any]:
    """Parse Next.js App Router RSC flight text into {row_id: parsed_value}.

    Handles both JSON rows (`1c:{...}`) and length-prefixed UTF-8 text chunks (`2a:T3e8,...`).
    """
    rows: dict[str, Any] = {}
    raw_bytes = stream.encode("utf-8")
    pos = 0
    total = len(raw_bytes)

    while pos < total:
        # Skip leading newlines
        while pos < total and raw_bytes[pos : pos + 1] in (b"\n", b"\r"):
            pos += 1
        if pos >= total:
            break

        colon = raw_bytes.find(b":", pos)
        if colon == -1:
            break
        row_id = raw_bytes[pos:colon].decode("ascii", errors="ignore").strip()
        pos = colon + 1

        # Check for T<hex_len>,<bytes> text chunk
        if pos < total and raw_bytes[pos : pos + 1] == b"T":
            comma = raw_bytes.find(b",", pos + 1)
            if comma != -1:
                hex_len_str = raw_bytes[pos + 1 : comma].decode("ascii", errors="ignore")
                try:
                    byte_len = int(hex_len_str, 16)
                    start = comma + 1
                    end = min(total, start + byte_len)
                    rows[row_id] = raw_bytes[start:end].decode("utf-8", errors="replace")
                    pos = end
                    continue
                except ValueError:
                    pass

        nl = raw_bytes.find(b"\n", pos)
        if nl == -1:
            nl = total
        payload = raw_bytes[pos:nl].decode("utf-8", errors="replace").strip()
        pos = nl + 1

        if not row_id or not payload:
            continue
        if payload[0] in ("{", "[", '"'):
            try:
                rows[row_id] = json.loads(payload)
            except json.JSONDecodeError:
                pass
    return rows


def _resolve_rsc_val(val: Any, rows: dict[str, Any]) -> Optional[str]:
    if not isinstance(val, str):
        return None
    if val in ("$undefined", "$null", ""):
        return None
    if val.startswith("$") and len(val) > 1 and not val.startswith("$D") and not val.startswith("$L"):
        ref = val[1:]
        target = rows.get(ref)
        if isinstance(target, str):
            return target.strip() or None
        return None
    return val.strip() or None


def extract_rsc_enrichment(html: str) -> tuple[dict[str, str], dict[str, str]]:
    """Extract ({weibo_id: full_text}, {weibo_id: image_desc}) from Next.js RSC flight chunks.

    Enables retrieving untruncated post text and collapsed image descriptions directly from
    feed list pages without hitting /weibo/<id> detail URLs (respecting robots.txt).
    """
    chunks = _NEXT_F_PUSH_RE.findall(html)
    if not chunks:
        return {}, {}

    parts: list[str] = []
    for raw in chunks:
        try:
            parts.append(json.loads(raw))
        except json.JSONDecodeError:
            continue
    stream = "".join(parts)
    if not stream:
        return {}, {}

    rows = _parse_rsc_flight_rows(stream)
    texts: dict[str, str] = {}
    image_descs: dict[str, str] = {}

    # 1. Direct Weibo record objects (e.g. {"id": "5372...", "text": "..."})
    for val in rows.values():
        if isinstance(val, dict) and isinstance(val.get("id"), str) and isinstance(val.get("text"), str):
            wid = val["id"].strip()
            txt = _resolve_rsc_val(val["text"], rows)
            if wid and txt and len(txt) > len(texts.get(wid, "")):
                texts[wid] = txt

    # 2. Walk React element trees to pair collapsible text blocks with ImagePlaceholder weiboId + description
    def _walk(node: Any) -> Optional[str]:
        """Walk RSC tree and return last seen collapsible text to pair with sibling weiboId."""
        if isinstance(node, dict):
            if "weiboId" in node and "description" in node:
                wid = str(node.get("weiboId") or "").strip()
                desc = _resolve_rsc_val(node.get("description"), rows)
                if wid and desc:
                    image_descs[wid] = desc
                return None
            if "collapsed" in node and "text" in node:
                return _resolve_rsc_val(node.get("text"), rows)
            for v in node.values():
                _walk(v)
            return None

        if isinstance(node, list):
            pending_text: Optional[str] = None
            for item in node:
                # Look for immediate sibling ImagePlaceholder dict inside ["$", "$L1a", null, {weiboId, description}]
                if (
                    isinstance(item, list)
                    and len(item) >= 4
                    and isinstance(item[3], dict)
                    and "weiboId" in item[3]
                    and "description" in item[3]
                ):
                    props = item[3]
                    wid = str(props.get("weiboId") or "").strip()
                    desc = _resolve_rsc_val(props.get("description"), rows)
                    if wid and desc:
                        image_descs[wid] = desc
                    if wid and pending_text and len(pending_text) > len(texts.get(wid, "")):
                        texts[wid] = pending_text
                    pending_text = None
                else:
                    found_txt = _walk(item)
                    if found_txt:
                        pending_text = found_txt
            return pending_text
        return None

    for val in rows.values():
        if isinstance(val, list):
            _walk(val)

    return texts, image_descs


@dataclass
class HtmlNode:
    """Lightweight DOM tree node built with stdlib html.parser."""

    tag: str
    attrs: dict[str, str] = field(default_factory=dict)
    children: list["HtmlNode"] = field(default_factory=list)
    text_parts: list[str] = field(default_factory=list)
    parent: Optional["HtmlNode"] = None

    def classes(self) -> set[str]:
        return set(self.attrs.get("class", "").split())

    def has_class(self, cls_name: str) -> bool:
        return cls_name in self.classes()

    def get_text(self, separator: str = "") -> str:
        """Recursively collect text content, converting <br> into newlines."""
        out: list[str] = []

        def _walk(node: HtmlNode) -> None:
            if node.tag in ("script", "style", "svg"):
                return
            if node.tag == "br":
                out.append("\n")
                return
            if node.tag == "#text":
                out.append("".join(node.text_parts))
                return
            for child in node.children:
                _walk(child)

        _walk(self)
        joined = separator.join(out) if separator else "".join(out)
        # Normalize Windows newlines and excessive blank spaces around lines
        joined = joined.replace("\r\n", "\n").replace("\r", "\n")
        return joined.strip()

    def iter_descendants(self) -> list["HtmlNode"]:
        result: list[HtmlNode] = []
        stack = list(reversed(self.children))
        while stack:
            node = stack.pop()
            if node.tag != "#text":
                result.append(node)
                stack.extend(reversed(node.children))
        return result

    def find_all(
        self,
        tag: Optional[str] = None,
        class_contains: Optional[str] = None,
        attr_key: Optional[str] = None,
        attr_val: Optional[str] = None,
    ) -> list["HtmlNode"]:
        matches: list[HtmlNode] = []
        for node in self.iter_descendants():
            if tag and node.tag != tag:
                continue
            if class_contains and not node.has_class(class_contains):
                continue
            if attr_key is not None:
                val = node.attrs.get(attr_key)
                if val is None:
                    continue
                if attr_val is not None and val != attr_val:
                    continue
            matches.append(node)
        return matches

    def find_first(
        self,
        tag: Optional[str] = None,
        class_contains: Optional[str] = None,
        attr_key: Optional[str] = None,
        attr_val: Optional[str] = None,
    ) -> Optional["HtmlNode"]:
        hits = self.find_all(tag=tag, class_contains=class_contains, attr_key=attr_key, attr_val=attr_val)
        return hits[0] if hits else None


class _TreeBuilder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = HtmlNode(tag="document")
        self._stack: list[HtmlNode] = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        attr_map = {k: (v if v is not None else "") for k, v in attrs}
        node = HtmlNode(tag=tag.lower(), attrs=attr_map, parent=self._stack[-1])
        self._stack[-1].children.append(node)
        if node.tag not in _VOID_TAGS:
            self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        attr_map = {k: (v if v is not None else "") for k, v in attrs}
        node = HtmlNode(tag=tag.lower(), attrs=attr_map, parent=self._stack[-1])
        self._stack[-1].children.append(node)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        for i in range(len(self._stack) - 1, 0, -1):
            if self._stack[i].tag == t:
                del self._stack[i:]
                break

    def handle_data(self, data: str) -> None:
        if not data:
            return
        text_node = HtmlNode(tag="#text", text_parts=[data], parent=self._stack[-1])
        self._stack[-1].children.append(text_node)


def parse_html(html: str) -> HtmlNode:
    builder = _TreeBuilder()
    builder.feed(html)
    builder.close()
    return builder.root


def _extract_pagination(root: HtmlNode) -> tuple[bool, int]:
    """Return (has_next_page, max_page_seen) across all <nav aria-label='分页导航'> nodes.

    Next.js App Router Suspense streaming emits both a fallback skeleton <nav> and a
    resolved streamed <nav>; inspecting all matching <nav> elements ensures we never
    stop early on the skeleton.
    """
    navs = root.find_all(tag="nav", attr_key="aria-label", attr_val="分页导航")
    if not navs:
        return False, 1
    has_next = False
    max_page = 1
    for nav in navs:
        if nav.find_first(tag="a", attr_key="aria-label", attr_val="下一页") is not None:
            has_next = True
        for a in nav.find_all(tag="a", attr_key="href"):
            qs = parse_qs(urlparse(a.attrs["href"]).query)
            for p in qs.get("page", []):
                if p.isdigit():
                    max_page = max(max_page, int(p))
    return has_next, max_page


def _extract_card_header(header_div: HtmlNode) -> tuple[str, str, int, Optional[str]]:
    """Extract (author, published_at, retweet_by_tk_count, weibo_detail_url) from a Weibo header block."""
    author = "tombkeeper"
    published_at = ""
    retweet_count = 0
    source_url: Optional[str] = None

    for a in header_div.find_all(tag="a", attr_key="href"):
        href = a.attrs["href"]
        if "weibo.com/u/" in href or "weibo.com/n/" in href:
            txt = a.get_text()
            if txt:
                author = txt
        elif "weibo.com/detail/" in href:
            source_url = href

    for span in header_div.find_all(tag="span"):
        txt = span.get_text()
        if not published_at and _DATETIME_RE.match(txt):
            published_at = txt
        m_rt = _RETWEET_RE.search(txt)
        if m_rt:
            retweet_count = max(retweet_count, int(m_rt.group(1)))

    # Fallback: author might be plain text in first div if quoted user has no profile link
    if author == "tombkeeper":
        first_col = header_div.find_first(tag="div", class_contains="flex-1")
        if first_col:
            for child in first_col.children:
                if child.tag in ("a", "span", "div") and child.tag != "#text":
                    candidate = child.get_text()
                    if candidate and not _DATETIME_RE.match(candidate) and "被tk转发" not in candidate:
                        # Avoid taking the timestamp wrapper div
                        if not child.find_first(tag="span", class_contains="whitespace-nowrap"):
                            author = candidate
                            break

    return author, published_at, retweet_count, source_url


def _extract_image_desc_blocks(container: HtmlNode) -> tuple[bool, Optional[str]]:
    """Extract (has_images, combined_image_desc) from dashed image-description boxes."""
    has_images = False
    descs: list[str] = []
    candidates: list[HtmlNode] = []
    if container.tag == "div" and container.has_class("border-dashed"):
        candidates.append(container)
    candidates.extend(container.find_all(tag="div", class_contains="border-dashed"))
    for div in candidates:
        h4 = div.find_first(tag="h4")
        if h4 and "图片描述" in h4.get_text():
            has_images = True
            for p in div.find_all(tag="p"):
                txt = p.get_text()
                if txt:
                    descs.append(txt)
    return has_images, ("\n\n".join(descs) if descs else None)


def _extract_prose_body(body_div: HtmlNode) -> tuple[str, bool]:
    """Extract text body and truncation flag from a Weibo body block."""
    is_truncated = False
    for btn in body_div.find_all(tag="button"):
        if "展开" in btn.get_text():
            is_truncated = True
    prose_spans = body_div.find_all(tag="span", class_contains="prose")
    if prose_spans:
        parts: list[str] = []
        for sp in prose_spans:
            t = sp.get_text()
            if t and t != "...":
                parts.append(t)
        return "\n".join(parts).strip(), is_truncated
    return body_div.get_text(), is_truncated


def parse_weibo_feed_html(html: str, base_url: str = BASE_URL) -> tuple[list[Document], bool, int]:
    """Parse a tombkeeper.io Weibo feed page HTML into Documents + pagination metadata."""
    root = parse_html(html)
    has_next, max_page = _extract_pagination(root)
    rsc_texts, rsc_img_descs = extract_rsc_enrichment(html)
    docs: list[Document] = []
    fetched_ts = now_iso()

    for article in root.find_all(tag="article"):
        card = article.find_first(tag="div", class_contains="group")
        if card is None:
            continue

        # Identify direct structural sections of the outer card
        direct_divs = [c for c in card.children if c.tag == "div"]
        if not direct_divs:
            continue

        header_div: Optional[HtmlNode] = None
        body_div: Optional[HtmlNode] = None
        quoted_div: Optional[HtmlNode] = None
        footer_div: Optional[HtmlNode] = None
        outer_img_has = False
        outer_img_descs: list[str] = []

        for d in direct_divs:
            cls = d.classes()
            if "justify-between" in cls and header_div is None:
                header_div = d
            elif "leading-relaxed" in cls and body_div is None:
                body_div = d
            elif "border-dashed" in cls:
                has_img, desc = _extract_image_desc_blocks(d)
                outer_img_has = outer_img_has or has_img
                if desc:
                    outer_img_descs.append(desc)
            elif "bg-zinc-50" in cls and "rounded-lg" in cls and quoted_div is None:
                quoted_div = d
            elif "border-t" in cls:
                footer_div = d

        if header_div is None:
            continue

        author, published_at, rt_count, source_url = _extract_card_header(header_div)

        # Resolve canonical post ID from footer /weibo/<id> or weibo.com/detail/<id>
        raw_id: Optional[str] = None
        detail_href: Optional[str] = None
        if footer_div:
            for a in footer_div.find_all(tag="a", attr_key="href"):
                m = _WEIBO_ID_RE.search(a.attrs["href"])
                if m:
                    raw_id = m.group(1)
                    detail_href = a.attrs["href"]
                    break
        if not raw_id and source_url:
            m = _WEIBO_DETAIL_RE.search(source_url)
            if m:
                raw_id = m.group(1)
        if not raw_id:
            continue

        body_text = ""
        is_truncated = False
        if body_div:
            body_text, is_truncated = _extract_prose_body(body_div)
            has_img2, desc2 = _extract_image_desc_blocks(body_div)
            outer_img_has = outer_img_has or has_img2
            if desc2:
                outer_img_descs.append(desc2)

        quoted_author: Optional[str] = None
        quoted_at: Optional[str] = None
        quoted_id: Optional[str] = None
        quoted_body: Optional[str] = None
        quoted_rt_count = 0

        if quoted_div:
            q_divs = [c for c in quoted_div.children if c.tag == "div"]
            for qd in q_divs:
                qcls = qd.classes()
                if "justify-between" in qcls and quoted_at is None:
                    q_auth, q_time, q_rt, q_src = _extract_card_header(qd)
                    quoted_author = q_auth
                    quoted_at = q_time or None
                    quoted_rt_count = q_rt
                    if q_src:
                        m = _WEIBO_DETAIL_RE.search(q_src)
                        if m:
                            quoted_id = m.group(1)
                elif "leading-relaxed" in qcls and quoted_body is None:
                    q_text, q_trunc = _extract_prose_body(qd)
                    quoted_body = q_text
                    is_truncated = is_truncated or q_trunc
                elif "border-dashed" in qcls:
                    q_has_img, q_desc = _extract_image_desc_blocks(qd)
                    outer_img_has = outer_img_has or q_has_img
                    if q_desc:
                        outer_img_descs.append(f"（原博配图）{q_desc}")

        # Enrich with untruncated text and collapsed image descriptions from Next.js RSC payload
        rsc_full_body = rsc_texts.get(raw_id)
        if rsc_full_body and (is_truncated or len(rsc_full_body) > len(body_text)):
            body_text = rsc_full_body
            is_truncated = False

        rsc_main_img = rsc_img_descs.get(raw_id)
        if rsc_main_img and rsc_main_img not in outer_img_descs:
            outer_img_descs.append(rsc_main_img)
            outer_img_has = True

        if quoted_id:
            rsc_q_body = rsc_texts.get(quoted_id)
            if rsc_q_body and (not quoted_body or len(rsc_q_body) > len(quoted_body)):
                quoted_body = rsc_q_body
            rsc_q_img = rsc_img_descs.get(quoted_id)
            if rsc_q_img:
                tagged_q_img = f"（原博配图）{rsc_q_img}"
                if tagged_q_img not in outer_img_descs and rsc_q_img not in outer_img_descs:
                    outer_img_descs.append(tagged_q_img)
                    outer_img_has = True

        url = urljoin(base_url, detail_href) if detail_href else f"{base_url}/weibo/{raw_id}"
        doc = Document(
            id=f"weibo:{raw_id}",
            source="weibo",
            author=author,
            published_at=published_at,
            is_original=(quoted_div is None),
            retweet_by_tk_count=rt_count,
            body=body_text,
            quoted_author=quoted_author,
            quoted_at=quoted_at,
            quoted_id=quoted_id,
            quoted_body=quoted_body,
            quoted_retweet_by_tk_count=quoted_rt_count,
            image_desc="\n\n".join(outer_img_descs) if outer_img_descs else None,
            has_images=outer_img_has,
            is_truncated=is_truncated,
            url=url,
            source_url=source_url,
            fetched_at=fetched_ts,
        )
        docs.append(doc)

    return docs, has_next, max_page


def parse_article_list_html(html: str, section: str, base_url: str = BASE_URL) -> tuple[list[Document], bool, int]:
    """Parse /wechat, /baidu, or /xfocus list page HTML into summary Documents."""
    root = parse_html(html)
    has_next, max_page = _extract_pagination(root)
    docs: list[Document] = []
    fetched_ts = now_iso()

    for article in root.find_all(tag="article"):
        h3 = article.find_first(tag="h3")
        title = h3.get_text() if h3 else None

        published_at = ""
        for p in article.find_all(tag="p"):
            txt = p.get_text()
            if _DATETIME_RE.match(txt):
                published_at = txt
                break

        detail_href: Optional[str] = None
        raw_id: Optional[str] = None
        source_url: Optional[str] = None

        for a in article.find_all(tag="a", attr_key="href"):
            href = a.attrs["href"]
            if a.attrs.get("aria-label") == "打开原文链接":
                source_url = href
            m = _ARTICLE_PATH_RE.match(href)
            if m and m.group(1) == section:
                detail_href = href
                raw_id = m.group(2)

        if not raw_id or not detail_href:
            continue

        body_div = article.find_first(tag="div", class_contains="leading-relaxed")
        body_text, is_truncated = _extract_prose_body(body_div) if body_div else ("", True)
        has_images, img_desc = _extract_image_desc_blocks(article)

        docs.append(
            Document(
                id=f"{section}:{raw_id}",
                source=section,
                author="tombkeeper",
                published_at=published_at,
                is_original=True,
                title=title,
                body=body_text,
                image_desc=img_desc,
                has_images=has_images,
                is_truncated=is_truncated,
                url=urljoin(base_url, detail_href),
                source_url=source_url,
                fetched_at=fetched_ts,
            )
        )

    return docs, has_next, max_page


def parse_article_detail_html(
    html: str, section: str, raw_id: str, url: str, fallback_doc: Optional[Document] = None
) -> Document:
    """Parse full SSR article detail page (/wechat/<id>, /baidu/<id>, /xfocus/<id>)."""
    root = parse_html(html)
    main_el = root.find_first(tag="main") or root

    h1 = main_el.find_first(tag="h1")
    title = h1.get_text() if h1 else (fallback_doc.title if fallback_doc else None)

    published_at = fallback_doc.published_at if fallback_doc else ""
    source_url = fallback_doc.source_url if fallback_doc else None

    header = main_el.find_first(tag="header")
    if header:
        for span in header.find_all(tag="span"):
            txt = span.get_text()
            if _DATETIME_RE.match(txt):
                published_at = txt
                break
        for a in header.find_all(tag="a", attr_key="href"):
            href = a.attrs["href"]
            if href.startswith("http"):
                source_url = href
                break

    article = main_el.find_first(tag="article") or main_el
    body_blocks: list[str] = []
    image_descs: list[str] = []
    has_images = False

    # Walk content container preserving chronological order of text paragraphs & image descriptions
    content_root = article
    direct_divs = [c for c in article.children if c.tag == "div"]
    if len(direct_divs) == 1:
        content_root = direct_divs[0]

    for child in content_root.children:
        if child.tag == "#text":
            txt = child.get_text()
            if txt:
                body_blocks.append(txt)
        elif child.tag == "p":
            txt = child.get_text()
            if txt:
                body_blocks.append(txt)
        elif child.tag == "div" and child.has_class("border-dashed"):
            h_img, desc = _extract_image_desc_blocks(child)
            if not h_img:
                h4 = child.find_first(tag="h4")
                if h4 and "图片描述" in h4.get_text():
                    h_img = True
                    ps = [p.get_text() for p in child.find_all(tag="p") if p.get_text()]
                    desc = "\n\n".join(ps) if ps else None
            has_images = has_images or h_img
            if desc:
                image_descs.append(desc)
                body_blocks.append(f"> **[配图描述]** {desc}")
        else:
            txt = child.get_text()
            if txt:
                body_blocks.append(txt)

    return Document(
        id=f"{section}:{raw_id}",
        source=section,
        author="tombkeeper",
        published_at=published_at,
        is_original=True,
        title=title,
        body="\n\n".join(body_blocks).strip(),
        image_desc="\n\n".join(image_descs) if image_descs else None,
        has_images=has_images,
        is_truncated=False,
        url=url,
        source_url=source_url,
        fetched_at=now_iso(),
    )


class TombkeeperIOAdapter(SourceAdapter):
    """Polite SSR HTTP adapter for https://tombkeeper.io/."""

    def __init__(
        self,
        base_url: str = BASE_URL,
        min_delay: float = 1.5,
        max_delay: float = 2.5,
        timeout: int = 25,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.min_delay = min_delay
        self.max_delay = max_delay
        self.timeout = timeout
        self._last_request_ts: float = 0.0

    def _sleep_politely(self) -> None:
        if self._last_request_ts <= 0:
            return
        target_gap = random.uniform(self.min_delay, self.max_delay)
        elapsed = time.monotonic() - self._last_request_ts
        if elapsed < target_gap:
            time.sleep(target_gap - elapsed)

    def fetch_html(self, url: str, retries: int = 5) -> str:
        last_err: Optional[Exception] = None
        for attempt in range(retries):
            self._sleep_politely()
            req = Request(
                url,
                headers={
                    "User-Agent": DEFAULT_USER_AGENT,
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                },
            )
            try:
                with urlopen(req, timeout=self.timeout) as resp:
                    self._last_request_ts = time.monotonic()
                    charset = resp.headers.get_content_charset() or "utf-8"
                    return resp.read().decode(charset, errors="replace")
            except HTTPError as exc:
                self._last_request_ts = time.monotonic()
                last_err = exc
                if exc.code in (429, 500, 502, 503, 504) and attempt + 1 < retries:
                    time.sleep(2.5 * (2**attempt))
                    continue
                raise
            except (URLError, TimeoutError, HTTPException, OSError) as exc:
                self._last_request_ts = time.monotonic()
                last_err = exc
                if attempt + 1 < retries:
                    time.sleep(2.0 * (2**attempt))
                    continue
                raise
        assert last_err is not None
        raise last_err

    def fetch_weibo_range(
        self,
        start_date: str,
        end_date: str,
        max_pages: int = 20,
        original_only: bool = False,
    ) -> list[Document]:
        """Fetch Weibo posts in [start_date, end_date] using feed list pages only (respects robots.txt)."""
        all_docs: list[Document] = []
        seen_ids: set[str] = set()

        for page in range(1, max_pages + 1):
            params: dict[str, Any] = {"page": page, "startDate": start_date, "endDate": end_date}
            if original_only:
                params["isOriginal"] = "true"
            qs = urlencode(params)
            url = f"{self.base_url}/?{qs}"
            html = self.fetch_html(url)
            page_docs, has_next, _ = parse_weibo_feed_html(html, base_url=self.base_url)
            if not page_docs:
                break
            new_on_page = 0
            for doc in page_docs:
                if doc.id not in seen_ids:
                    seen_ids.add(doc.id)
                    all_docs.append(doc)
                    new_on_page += 1
            if not has_next or new_on_page == 0:
                break

        return all_docs

    def fetch_articles_page_range(
        self,
        section: str = "wechat",
        start_page: int = 1,
        max_pages: int = 5,
        fetch_full: bool = True,
        existing_full_ids: Optional[set[str]] = None,
    ) -> tuple[list[Document], int, bool]:
        """Fetch a resumable page slice [start_page .. start_page+max_pages-1] of articles.

        Returns (fetched_docs, next_page, has_more).
        """
        if section not in ("wechat", "baidu", "xfocus"):
            raise ValueError(f"Unsupported article section: {section}")

        summaries: list[Document] = []
        seen_ids: set[str] = set()
        last_page = start_page - 1
        has_more = False

        for page in range(start_page, start_page + max_pages):
            url = f"{self.base_url}/{section}?page={page}"
            html = self.fetch_html(url)
            page_docs, has_next, _ = parse_article_list_html(html, section=section, base_url=self.base_url)
            last_page = page
            has_more = has_next
            if not page_docs:
                has_more = False
                break
            for doc in page_docs:
                if doc.id not in seen_ids:
                    seen_ids.add(doc.id)
                    summaries.append(doc)
            if not has_next:
                break

        if not fetch_full:
            return summaries, last_page + 1, has_more

        skip_ids = existing_full_ids or set()
        full_docs: list[Document] = []
        for idx, summary in enumerate(summaries, 1):
            if summary.id in skip_ids:
                continue
            print(
                f"[backfill] Fetching /{section} detail ({idx}/{len(summaries)}): {summary.title or summary.raw_id}",
                flush=True,
            )
            detail_html = self.fetch_html(summary.url)
            full_doc = parse_article_detail_html(
                detail_html,
                section=section,
                raw_id=summary.raw_id,
                url=summary.url,
                fallback_doc=summary,
            )
            full_docs.append(full_doc)
        return full_docs, last_page + 1, has_more

    def fetch_articles(
        self,
        section: str = "wechat",
        max_pages: int = 2,
        fetch_full: bool = True,
        limit: Optional[int] = None,
        existing_full_ids: Optional[set[str]] = None,
    ) -> list[Document]:
        """Fetch articles from /wechat, /baidu, or /xfocus (allowed by robots.txt).

        Skips detail HTTP requests for IDs already present in existing_full_ids.
        """
        if section not in ("wechat", "baidu", "xfocus"):
            raise ValueError(f"Unsupported article section: {section}")

        summaries: list[Document] = []
        seen_ids: set[str] = set()
        for page in range(1, max_pages + 1):
            url = f"{self.base_url}/{section}?page={page}"
            html = self.fetch_html(url)
            page_docs, has_next, _ = parse_article_list_html(html, section=section, base_url=self.base_url)
            if not page_docs:
                break
            for doc in page_docs:
                if doc.id not in seen_ids:
                    seen_ids.add(doc.id)
                    summaries.append(doc)
                    if limit and len(summaries) >= limit:
                        break
            if (limit and len(summaries) >= limit) or not has_next:
                break

        if not fetch_full:
            return summaries

        skip_ids = existing_full_ids or set()
        full_docs: list[Document] = []
        for idx, summary in enumerate(summaries, 1):
            if summary.id in skip_ids:
                continue
            print(f"[sync] Fetching /{section} detail ({idx}/{len(summaries)}): {summary.title or summary.raw_id}", flush=True)
            detail_html = self.fetch_html(summary.url)
            full_doc = parse_article_detail_html(
                detail_html,
                section=section,
                raw_id=summary.raw_id,
                url=summary.url,
                fallback_doc=summary,
            )
            full_docs.append(full_doc)
        return full_docs
