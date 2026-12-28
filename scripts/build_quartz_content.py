#!/usr/bin/env python3
"""Export kb/distilled/ into Wikilink-connected Markdown for Quartz v4.

Zero external dependencies (Python 3.10+ stdlib only).

Reads plain-text distilled assets from <kb-dir>/distilled/:
  - INDEX.md           -> <out-dir>/index.md
  - topics/*.md        -> <out-dir>/topics/*.md + topics/index.md
  - archive/YYYY.md    -> <out-dir>/archive/YYYY.md + archive/index.md
  - daily/YYYY-MM.md   -> <out-dir>/daily/YYYY-MM.md + daily/index.md

Optionally reads <kb-dir>/meta/tags/*.jsonl to compute high-value topic co-occurrence
for knowledge graph links (degrades gracefully if tags are absent).
"""

from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import re
import shutil
import sys
from typing import Optional

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.prompts import TOPIC_TAXONOMY
from scripts.schema import SKILL_ROOT, resolve_kb_dir

SLUG_TO_TOPIC: dict[str, str] = {slug: name for name, slug in TOPIC_TAXONOMY.items()}

_CITATION_RE = re.compile(
    r"\[\s*(\d{4}-\d{2}-\d{2})\s*\|\s*(?:(weibo|wechat|baidu|xfocus):)?([A-Za-z0-9_-]+)\s*\](?!\()"
)
_NUMERIC_ID_RE = re.compile(r"^\d{10,22}$")
_ARCHIVE_TOPIC_ITEM_RE = re.compile(r"([^·]+?)\s*\((\d+)\)")
_INDEX_TOPIC_LINK_RE = re.compile(r"\[([^\]]+)\]\(topics/([^)/]+)\.md\)")
_INDEX_ARCHIVE_LINK_RE = re.compile(r"\[([^\]]+)\]\(archive/(\d{4})\.md\)")
_ADJACENT_LINK_RE = re.compile(r"(\]\(https?://[^)\s]+\))(?=\[)")
_FENCE_RE = re.compile(r"^\s*```")


def _yaml_quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _format_frontmatter(
    title: str,
    tags: Optional[list[str]] = None,
    description: Optional[str] = None,
) -> str:
    lines = ["---", f"title: {_yaml_quote(title)}"]
    if tags:
        lines.append("tags:")
        for tag in tags:
            lines.append(f"  - {_yaml_quote(tag)}")
    if description:
        clean_desc = " ".join(description.split())
        if len(clean_desc) > 160:
            clean_desc = clean_desc[:157].rstrip() + "..."
        lines.append(f"description: {_yaml_quote(clean_desc)}")
    lines.append("---")
    return "\n".join(lines) + "\n\n"


def _split_leading_h1(markdown: str, fallback_title: str) -> tuple[str, str]:
    """Strip the first leading '# Title' heading so Quartz does not render duplicate H1s."""
    lines = markdown.lstrip("\ufeff").splitlines()
    idx = 0
    while idx < len(lines) and not lines[idx].strip():
        idx += 1
    if idx < len(lines) and lines[idx].startswith("# "):
        title = lines[idx][2:].strip() or fallback_title
        body_lines = lines[idx + 1 :]
        while body_lines and not body_lines[0].strip():
            body_lines.pop(0)
        return title, "\n".join(body_lines).rstrip() + "\n"
    return fallback_title, "\n".join(lines).rstrip() + "\n"


def _citation_to_link(match: re.Match[str]) -> str:
    date_str, source, doc_id = match.group(1), match.group(2), match.group(3)
    resolved_src = source
    if not resolved_src:
        if _NUMERIC_ID_RE.match(doc_id):
            resolved_src = "weibo"
        else:
            return match.group(0)
    if resolved_src == "weibo":
        url = f"https://weibo.com/detail/{doc_id}"
    else:
        url = f"https://tombkeeper.io/{resolved_src}/{doc_id}"
    return f"[{date_str} | {resolved_src}:{doc_id}]({url})"


def linkify_citations(markdown: str) -> tuple[str, Counter[str]]:
    """Convert bare [YYYY-MM-DD | source:id] citations to clickable Markdown links outside code fences.

    Also separates adjacent links with a space so CommonMark does not parse '][' as reference links.
    Returns (converted_markdown, year_counter).
    """
    out_lines: list[str] = []
    year_counts: Counter[str] = Counter()
    in_fence = False

    for line in markdown.splitlines():
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            out_lines.append(line)
            continue
        if in_fence:
            out_lines.append(line)
            continue

        for m in _CITATION_RE.finditer(line):
            year_counts[m.group(1)[:4]] += 1

        # Also count already-linked citations like [2024-01-01 | weibo:...](https://...)
        for m in re.finditer(r"\[(\d{4})-\d{2}-\d{2}\s*\|", line):
            pass  # avoid double counting bare citations; handled cleanly below

        converted = _CITATION_RE.sub(_citation_to_link, line)
        # Ensure back-to-back links such as `[a](url1)[b](url2)` have a space separator
        converted = _ADJACENT_LINK_RE.sub(r"\1 ", converted)
        out_lines.append(converted)

    return "\n".join(out_lines).rstrip() + "\n", year_counts


def _clean_index_summary(summary: str) -> str:
    """Trim broken trailing citation fragments left by fixed-length INDEX.md truncation."""
    s = summary.strip()
    # Drop trailing incomplete bracketed citation fragment, e.g. `[2025-03-0` or `[2014-05-14 | weibo:37100`
    s = re.sub(r"\s*\[[^\]]*$", "", s)
    # Convert any complete inline citations inside the preview into plain clickable links
    s, _ = linkify_citations(s)
    s = s.strip().rstrip("，,；;、：:")
    if s and s[-1] not in "。！？….)）\"'”」":
        s += "…"
    return s


def compute_topic_cooccurrence(tags_dir: Path, min_score: int = 4) -> dict[str, Counter[str]]:
    """Compute pairwise topic co-occurrence counts from meta/tags/*.jsonl for high-value docs."""
    cooc: dict[str, Counter[str]] = {name: Counter() for name in TOPIC_TAXONOMY}
    if not tags_dir.exists():
        return cooc

    for path in sorted(tags_dir.glob("*.jsonl")):
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            if not raw_line.strip():
                continue
            try:
                rec = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            if int(rec.get("value_score") or 0) < min_score:
                continue
            topics = [t for t in (rec.get("topics") or []) if t in TOPIC_TAXONOMY]
            if len(topics) < 2:
                continue
            unique_topics = sorted(set(topics))
            for i, t1 in enumerate(unique_topics):
                for t2 in unique_topics[i + 1 :]:
                    cooc[t1][t2] += 1
                    cooc[t2][t1] += 1
    return cooc


def _extract_topic_description(body: str) -> str:
    in_overview = False
    for line in body.splitlines():
        if line.startswith("## 专题导览"):
            in_overview = True
            continue
        if in_overview:
            if line.startswith("## "):
                break
            if line.strip():
                plain = re.sub(r"\[\s*\d{4}-\d{2}-\d{2}\s*\|[^\]]*\](?:\([^)]*\))?", "", line)
                plain = re.sub(r"\*\*([^*]+)\*\*", r"\1", plain)
                return " ".join(plain.split())
    return ""


def _build_topics(
    distilled_dir: Path,
    out_dir: Path,
    cooc: dict[str, Counter[str]],
    archive_years: set[str],
) -> list[tuple[str, str, str]]:
    """Export topics/*.md and topics/index.md. Returns [(slug, title, summary)]."""
    src_topics = distilled_dir / "topics"
    dst_topics = out_dir / "topics"
    dst_topics.mkdir(parents=True, exist_ok=True)

    exported: list[tuple[str, str, str]] = []
    ordered_slugs = [slug for slug in TOPIC_TAXONOMY.values() if (src_topics / f"{slug}.md").exists()]
    if src_topics.exists():
        for p in sorted(src_topics.glob("*.md")):
            if p.stem not in ordered_slugs:
                ordered_slugs.append(p.stem)

    for slug in ordered_slugs:
        src_path = src_topics / f"{slug}.md"
        if not src_path.exists():
            continue
        raw = src_path.read_text(encoding="utf-8")
        default_title = SLUG_TO_TOPIC.get(slug, slug)
        title, body = _split_leading_h1(raw, default_title)
        linked_body, year_counts = linkify_citations(body)
        desc = _extract_topic_description(body)

        # Build related topics (top 4 co-occurring) and top cited years (top 6, sorted descending)
        related_links: list[str] = []
        if title in cooc:
            for other_topic, _cnt in cooc[title].most_common():
                other_slug = TOPIC_TAXONOMY.get(other_topic)
                if other_slug and other_slug != slug and (src_topics / f"{other_slug}.md").exists():
                    related_links.append(f"[[topics/{other_slug}|{other_topic}]]")
                if len(related_links) >= 4:
                    break

        cited_years = [y for y, _ in year_counts.most_common() if y in archive_years][:6]
        cited_years.sort(reverse=True)
        year_links = [f"[[archive/{y}|{y} 年]]" for y in cited_years]

        graph_lines = ["", "---", "", "## 关联知识图谱", ""]
        if related_links:
            graph_lines.append(f"- **关联专题**：{' · '.join(related_links)}")
        if year_links:
            graph_lines.append(f"- **高频引证年份**：{' · '.join(year_links)}")
        graph_lines.append("- **返回导航**：[[topics/index|十三领域全景专题]] · [[index|知识库总目录]]")
        graph_lines.append("")

        fm = _format_frontmatter(
            title=title,
            tags=["专题蒸馏", title],
            description=desc or f"tombkeeper 2003–2026 年关于「{title}」的全景蒸馏档案。",
        )
        (dst_topics / f"{slug}.md").write_text(fm + linked_body + "\n".join(graph_lines), encoding="utf-8")
        exported.append((slug, title, desc))

    # Folder index
    idx_lines = [
        "基于 tombkeeper 2003–2026 年全部公开记录，通过「小模型全量分诊 + 年代分层 Map-Reduce 归并」编译而成的 13 份全景专题档案。",
        "",
    ]
    for slug, title, desc in exported:
        short = _clean_index_summary(desc[:120]) if desc else ""
        if short:
            idx_lines.append(f"- **[[topics/{slug}|{title}]]**：{short}")
        else:
            idx_lines.append(f"- **[[topics/{slug}|{title}]]**")
    idx_lines.append("")
    idx_fm = _format_frontmatter(
        title="十三领域全景专题",
        tags=["目录", "专题蒸馏"],
        description="tombkeeper 二十三年公开思考的十三个领域全景蒸馏档案目录。",
    )
    (dst_topics / "index.md").write_text(idx_fm + "\n".join(idx_lines), encoding="utf-8")
    return exported


def _linkify_archive_topics_line(line: str) -> str:
    prefix = "- **年度高频专题**："
    if not line.startswith(prefix):
        return line
    rest = line[len(prefix) :].strip()
    if rest == "暂无":
        return line
    parts: list[str] = []
    for raw_item in rest.split("·"):
        item = raw_item.strip()
        m = _ARCHIVE_TOPIC_ITEM_RE.fullmatch(item)
        if m:
            tname, cnt = m.group(1).strip(), m.group(2)
            slug = TOPIC_TAXONOMY.get(tname)
            if slug:
                parts.append(f"[[topics/{slug}|{tname}]] ({cnt})")
                continue
        parts.append(item)
    return prefix + " · ".join(parts)


def _year_nav_bar(years_asc: list[str], idx: int) -> str:
    segs: list[str] = []
    if idx > 0:
        prev_y = years_asc[idx - 1]
        segs.append(f"← [[archive/{prev_y}|{prev_y} 年]]")
    segs.append("[[archive/index|编年史目录]]")
    segs.append("[[index|总目录]]")
    if idx + 1 < len(years_asc):
        next_y = years_asc[idx + 1]
        segs.append(f"[[archive/{next_y}|{next_y} 年]] →")
    return " ｜ ".join(segs)


def _build_archives(distilled_dir: Path, out_dir: Path) -> list[tuple[str, str]]:
    """Export archive/YYYY.md and archive/index.md. Returns [(year, meta_summary)] newest-first."""
    src_archive = distilled_dir / "archive"
    dst_archive = out_dir / "archive"
    dst_archive.mkdir(parents=True, exist_ok=True)
    if not src_archive.exists():
        years_asc: list[str] = []
    else:
        years_asc = sorted(p.stem for p in src_archive.glob("*.md") if p.stem.isdigit() and len(p.stem) == 4)

    summaries_by_year: dict[str, str] = {}
    for idx, year in enumerate(years_asc):
        raw = (src_archive / f"{year}.md").read_text(encoding="utf-8")
        default_title = f"tombkeeper {year} 年精华编年史"
        title, body = _split_leading_h1(raw, default_title)

        total_line = ""
        featured_line = ""
        new_lines: list[str] = []
        for line in body.splitlines():
            if line.startswith("- **年度收录**："):
                total_line = line.replace("- **年度收录**：", "").strip()
            elif line.startswith("- **精选收录**："):
                featured_line = line.replace("- **精选收录**：", "").strip()
            new_lines.append(_linkify_archive_topics_line(line))

        meta_desc = "；".join(p for p in (total_line, featured_line) if p)
        summaries_by_year[year] = meta_desc

        nav = _year_nav_bar(years_asc, idx)
        final_body = f"{nav}\n\n" + "\n".join(new_lines).rstrip() + f"\n\n---\n\n{nav}\n"
        fm = _format_frontmatter(
            title=title,
            tags=["年度编年史", f"{year}年"],
            description=f"{year} 年 tombkeeper 精华编年史（{meta_desc}）" if meta_desc else title,
        )
        (dst_archive / f"{year}.md").write_text(fm + final_body, encoding="utf-8")

    # Folder index (newest first)
    years_desc = list(reversed(years_asc))
    idx_lines = [
        "按年份与月份浏览 2003–2026 年全部高价值精选记录（评分 ≥ 4/5 或长文 ≥ 3/5），每条均附一句话提炼与原文直达链接。",
        "",
    ]
    for y in years_desc:
        meta = summaries_by_year.get(y, "")
        if meta:
            idx_lines.append(f"- **[[archive/{y}|{y} 年精华]]**：{meta}")
        else:
            idx_lines.append(f"- **[[archive/{y}|{y} 年精华]]**")
    idx_lines.append("")
    idx_fm = _format_frontmatter(
        title="2003–2026 年度精华编年史",
        tags=["目录", "年度编年史"],
        description="按年份浏览 tombkeeper 2003–2026 年高价值精选内容。",
    )
    (dst_archive / "index.md").write_text(idx_fm + "\n".join(idx_lines), encoding="utf-8")
    return [(y, summaries_by_year.get(y, "")) for y in years_desc]


def _build_daily(distilled_dir: Path, out_dir: Path, archive_years: set[str]) -> list[str]:
    """Export daily/YYYY-MM.md and daily/index.md. Returns [YYYY-MM] newest-first."""
    src_daily = distilled_dir / "daily"
    dst_daily = out_dir / "daily"
    dst_daily.mkdir(parents=True, exist_ok=True)
    if not src_daily.exists():
        months_desc: list[str] = []
    else:
        months_desc = sorted((p.stem for p in src_daily.glob("*.md")), reverse=True)

    for ym in months_desc:
        raw = (src_daily / f"{ym}.md").read_text(encoding="utf-8")
        default_title = f"{ym} 每日更新日志"
        title, body = _split_leading_h1(raw, default_title)

        mentioned_topics: list[str] = []
        for tname in TOPIC_TAXONOMY:
            if tname != "其他" and tname in body:
                mentioned_topics.append(tname)

        year = ym[:4]
        nav_lines = ["> [!info] 当月关联导航"]
        if year in archive_years:
            nav_lines.append(f"> - **年度编年史**：[[archive/{year}|{year} 年精华编年史]]")
        if mentioned_topics:
            topic_links = " · ".join(f"[[topics/{TOPIC_TAXONOMY[t]}|{t}]]" for t in mentioned_topics)
            nav_lines.append(f"> - **涉及专题**：{topic_links}")
        nav_lines.append("> - **返回目录**：[[daily/index|更新日志目录]] · [[index|知识库总目录]]")
        nav_block = "\n".join(nav_lines) + "\n\n"

        fm = _format_frontmatter(
            title=title,
            tags=["每日更新", ym],
            description=f"{ym} tombkeeper 知识库每日自动同步与增量提炼记录。",
        )
        (dst_daily / f"{ym}.md").write_text(fm + nav_block + body, encoding="utf-8")

    idx_lines = [
        "记录 GitHub Actions 每日自动增量同步的新帖、高价值提炼与专题修订日志。",
        "",
    ]
    for ym in months_desc:
        idx_lines.append(f"- **[[daily/{ym}|{ym} 每日更新日志]]**")
    if not months_desc:
        idx_lines.append("_暂无每日更新日志。_")
    idx_lines.append("")
    idx_fm = _format_frontmatter(
        title="每日同步更新日志",
        tags=["目录", "每日更新"],
        description="tombkeeper 知识库每日同步与增量蒸馏更新记录。",
    )
    (dst_daily / "index.md").write_text(idx_fm + "\n".join(idx_lines), encoding="utf-8")
    return months_desc


def _build_home_index(
    distilled_dir: Path,
    out_dir: Path,
    topics_exported: list[tuple[str, str, str]],
    archives_desc: list[tuple[str, str]],
    daily_months_desc: list[str],
) -> None:
    index_src = distilled_dir / "INDEX.md"
    raw = index_src.read_text(encoding="utf-8") if index_src.exists() else ""

    stat_lines: list[str] = []
    for line in raw.splitlines():
        if line.startswith(("- **更新时间**：", "- **收录规模**：", "- **时间跨度**：")):
            stat_lines.append(line)

    lines: list[str] = []
    if stat_lines:
        lines.append("> [!abstract] 知识库概览")
        for s in stat_lines:
            lines.append(f"> {s}")
        lines.append("")

    lines.extend(
        [
            "> [!note] 版权声明与致敬",
            "> 本站收录、蒸馏与索引所依据的全部微博、公众号（皮相专栏）、百度空间及 XFocus 原始公开内容，**著作权均归原作者 tombkeeper（于旸 / TK）所有**。本站仅作非商业个人学习、知识管理与 AI 智能体检索研究之用；微博原文统一跳转官方 `weibo.com/detail/<id>`。",
            "> ",
            "> 谨向 **tombkeeper** 二十三年来持续输出的理性、实证与工程洞察致敬，并向 **[tombkeeper.io](https://tombkeeper.io/)** 的整理与维护者致谢。",
            "",
            "## 十三领域全景专题",
            "",
            "按主题纵览 2003–2026 年的核心方法论、反直觉洞察与跨年代观点演进（右侧可打开关系图谱漫游）：",
            "",
        ]
    )

    # Prefer topic lines from INDEX.md (with cleaned summaries), fallback to exported list
    parsed_topic_lines: list[str] = []
    in_topics = False
    for line in raw.splitlines():
        if line.startswith("## 蒸馏专题目录"):
            in_topics = True
            continue
        if in_topics and line.startswith("## "):
            break
        if in_topics and _INDEX_TOPIC_LINK_RE.search(line):
            m = re.match(r"^- \*\*\[([^\]]+)\]\(topics/([^)/]+)\.md\)\*\*(?:：(.*))?$", line.strip())
            if m:
                tname, slug, summary = m.group(1), m.group(2), m.group(3) or ""
                if summary.strip():
                    parsed_topic_lines.append(f"- **[[topics/{slug}|{tname}]]**：{_clean_index_summary(summary)}")
                else:
                    parsed_topic_lines.append(f"- **[[topics/{slug}|{tname}]]**")

    if parsed_topic_lines:
        lines.extend(parsed_topic_lines)
    else:
        for slug, title, desc in topics_exported:
            if desc:
                lines.append(f"- **[[topics/{slug}|{title}]]**：{_clean_index_summary(desc[:120])}")
            else:
                lines.append(f"- **[[topics/{slug}|{title}]]**")

    lines.extend(["", "## 历史精华编年史（2003–2026）", ""])
    parsed_archive_lines: list[str] = []
    in_archive = False
    for line in raw.splitlines():
        if line.startswith("## 历史精华编年史"):
            in_archive = True
            continue
        if in_archive and line.startswith("## "):
            break
        if in_archive and _INDEX_ARCHIVE_LINK_RE.search(line):
            converted = _INDEX_ARCHIVE_LINK_RE.sub(r"[[archive/\2|\1]]", line.strip())
            parsed_archive_lines.append(converted)

    if parsed_archive_lines:
        lines.extend(parsed_archive_lines)
    else:
        for y, meta in archives_desc:
            lines.append(f"- **[[archive/{y}|{y} 年精华]]**：{meta}" if meta else f"- **[[archive/{y}|{y} 年精华]]**")

    lines.extend(["", "## 每日同步更新日志", ""])
    if daily_months_desc:
        for ym in daily_months_desc:
            lines.append(f"- **[[daily/{ym}|{ym} 更新日志]]**")
    else:
        lines.append("_暂无每日更新日志。_")
    lines.append("")

    fm = _format_frontmatter(
        title="tombkeeper 二十三年蒸馏知识库",
        tags=["首页", "知识库"],
        description="跨越 2003–2026 年的 tombkeeper 公开思考蒸馏百科：13 份全景专题档案、24 年精华编年史与每日更新日志。",
    )
    (out_dir / "index.md").write_text(fm + "\n".join(lines), encoding="utf-8")


def export_quartz_content(kb_dir: Path, out_dir: Path) -> dict[str, int]:
    """Build clean Quartz v4 content directory from <kb_dir>/distilled/."""
    distilled_dir = kb_dir.resolve() / "distilled"
    if not distilled_dir.exists():
        raise FileNotFoundError(f"Distilled directory not found: {distilled_dir}")

    out_resolved = out_dir.resolve()
    # Clean only the managed subdirectories + index.md so any stray custom files aren't unexpectedly nuked
    out_resolved.mkdir(parents=True, exist_ok=True)
    for sub in ("topics", "archive", "daily"):
        target = out_resolved / sub
        if target.exists():
            shutil.rmtree(target)
    idx_file = out_resolved / "index.md"
    if idx_file.exists():
        idx_file.unlink()

    archive_src = distilled_dir / "archive"
    archive_years = (
        {p.stem for p in archive_src.glob("*.md") if p.stem.isdigit() and len(p.stem) == 4}
        if archive_src.exists()
        else set()
    )
    cooc = compute_topic_cooccurrence(kb_dir.resolve() / "meta" / "tags", min_score=4)

    topics_exported = _build_topics(distilled_dir, out_resolved, cooc, archive_years)
    archives_desc = _build_archives(distilled_dir, out_resolved)
    daily_months_desc = _build_daily(distilled_dir, out_resolved, archive_years)
    _build_home_index(distilled_dir, out_resolved, topics_exported, archives_desc, daily_months_desc)
    # Disallow search engine crawling on private/preview deployments (copied to public/robots.txt by Quartz Assets)
    (out_resolved / "robots.txt").write_text("User-agent: *\nDisallow: /\n", encoding="utf-8")

    return {
        "topics": len(topics_exported),
        "archives": len(archives_desc),
        "daily_months": len(daily_months_desc),
        "total_pages": len(topics_exported) + len(archives_desc) + len(daily_months_desc) + 4,
    }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Export kb/distilled/ to Quartz v4 Markdown content.")
    parser.add_argument("--kb-dir", help="Knowledge base directory (default: TK_KB_DIR or <repo>/kb)")
    parser.add_argument(
        "--out-dir",
        default=str(SKILL_ROOT / "site" / "content"),
        help="Quartz content output directory (default: <repo>/site/content)",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    kb_dir = resolve_kb_dir(args.kb_dir)
    out_dir = Path(args.out_dir).expanduser().resolve()
    stats = export_quartz_content(kb_dir, out_dir)
    print(json.dumps({"kb_dir": str(kb_dir), "out_dir": str(out_dir), **stats}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
