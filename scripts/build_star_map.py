#!/usr/bin/env python3
"""Build the single-file Knowledge Star Map (知识星图) from distilled topic files.

Reads kb/distilled/topics/*.md, extracts concepts (### sections or bold group
headings), their one-line essence, and reference citations (weibo / wechat /
baidu / xfocus), then renders docs/index.html by injecting a JSON payload into
docs/star-map.template.html.

Zero third-party deps. Deterministic output (seeded by content) so the daily
workflow only commits when knowledge actually changes.

Usage:
    python3 scripts/build_star_map.py [--kb-dir kb] [--out docs/index.html]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

# ---------------------------------------------------------------- constants

# topic slug -> (display name, palette color)
TOPICS: dict[str, tuple[str, str]] = {
    "mental-models":          ("思维模型与认知", "#a78bfa"),
    "security-research":      ("网络安全与漏洞研究", "#fb7185"),
    "ai-llm":                 ("AI 与大模型", "#22d3ee"),
    "learning-growth":        ("学习与个人成长", "#fbbf24"),
    "information-management": ("信息管理与阅读", "#38bdf8"),
    "engineering-tech":       ("工程技术与架构", "#fb923c"),
    "medicine-health":        ("医学与健康", "#4ade80"),
    "economics-business":     ("经济与商业", "#f472b6"),
    "society-observation":    ("社会观察", "#818cf8"),
    "geopolitics":            ("地缘与国际", "#2dd4bf"),
    "history-humanities":     ("历史与人文", "#d4a373"),
    "life-consumer":          ("生活与消费防坑", "#a3e635"),
    "misc":                   ("跨维杂学", "#e879f9"),
}

REPO_BLOB = "https://github.com/luckyscript/tk-knowledge-skill/blob/main"

CITE_RE = re.compile(
    r"\[(\d{4}-\d{2}-\d{2})\s*\|\s*(?:(weibo|wechat|baidu|xfocus):)?([A-Za-z0-9_\-]+)\]"
)
SECTION_RE = re.compile(r"^###\s+(.*)$")
BOLD_RE = re.compile(r"^\*\*(.+?)\*\*")
H2_RE = re.compile(r"^##\s+(.*)$")
ENUM_PREFIX_RE = re.compile(r"^[一二三四五六七八九十]+、\s*")
NUM_PREFIX_RE = re.compile(r"^\d+[.、]\s*")
DATE_SUFFIX_RE = re.compile(r"[（(]\s*\d{4}-\d{2}[^）)]*新增[^）)]*[）)]\s*$")

# sections we never turn into stars
SKIP_H2 = {"专题导览", "观点演进时间线", "经典原话摘录"}


def ref_url(source: str, rid: str) -> str:
    if source == "weibo":
        return f"https://weibo.com/detail/{rid}"
    if source in ("baidu", "xfocus", "wechat"):
        return f"https://tombkeeper.io/{source}/{rid}"
    return f"https://tombkeeper.io/"


def parse_citations(text: str, limit: int = 6) -> list[dict]:
    out, seen = [], set()
    for m in CITE_RE.finditer(text):
        date, source, rid = m.group(1), m.group(2) or "weibo", m.group(3)
        key = (source, rid)
        if key in seen:
            continue
        seen.add(key)
        out.append({"d": date, "s": source, "url": ref_url(source, rid)})
        if len(out) >= limit:
            break
    return out


def clean_title(t: str) -> str:
    t = DATE_SUFFIX_RE.sub("", t.strip()).strip()
    t = ENUM_PREFIX_RE.sub("", t)
    t = NUM_PREFIX_RE.sub("", t)
    return t.rstrip("。.：: ")


def first_essence_line(body_lines: list[str]) -> str:
    """First substantive bullet/line, stripped of citations, as one-liner."""
    for ln in body_lines:
        s = ln.strip()
        if not s:
            continue
        s = re.sub(r"^[-*]\s*", "", s)
        s = CITE_RE.sub("", s)
        s = re.sub(r"\*\*(.+?)\*\*", r"\1", s)
        s = re.sub(r"\s{2,}", " ", s).strip(" ；;。")
        if len(s) >= 8:
            return s[:160] + ("…" if len(s) > 160 else "")
    return ""


def parse_topic(path: Path) -> list[dict]:
    """Extract concept blocks: ### sections, else bold paragraph headings."""
    lines = path.read_text(encoding="utf-8").splitlines()
    blocks: list[tuple[str, list[str]]] = []
    h2 = ""
    cur_title, cur_body = None, []

    def flush():
        nonlocal cur_title, cur_body
        if cur_title and cur_body:
            blocks.append((cur_title, cur_body))
        cur_title, cur_body = None, []

    has_sections = any(SECTION_RE.match(l) for l in lines)

    for ln in lines:
        m2 = H2_RE.match(ln)
        if m2:
            flush()
            h2 = m2.group(1).strip()
            continue
        if h2 in SKIP_H2:
            continue
        m3 = SECTION_RE.match(ln)
        if m3:
            flush()
            cur_title = clean_title(m3.group(1))
            continue
        if not has_sections or h2 == "关键观点与反直觉洞察":
            mb = BOLD_RE.match(ln.strip())
            if mb:
                flush()
                cur_title = clean_title(mb.group(1))
                # keep remainder of the bold line as body too
                rest = BOLD_RE.sub("", ln.strip(), count=1)
                cur_body = [rest] if rest.strip() else []
                continue
        if cur_title is not None:
            cur_body.append(ln)
    flush()

    concepts = []
    for title, body in blocks:
        text = "\n".join(body)
        refs = parse_citations(text)
        if not title:
            continue
        essence = first_essence_line(body)
        if not essence:
            essence = title
        concepts.append({"t": title, "e": essence, "refs": refs, "h2": h2})
    # dedupe identical titles inside one topic
    uniq, seen = [], set()
    for c in concepts:
        if c["t"] in seen:
            continue
        seen.add(c["t"])
        uniq.append(c)
    return uniq


# ---------------------------------------------------------------- layout

def constellation_centers(n: int) -> list[tuple[float, float, float]]:
    """Fibonacci sphere placement, gently flattened for readability."""
    pts = []
    golden = 2.399963229728653
    for i in range(n):
        y = 1 - 2 * (i + 0.5) / n
        r = (1 - y * y) ** 0.5
        th = golden * i
        pts.append((r * __import__("math").cos(th), y * 0.72, r * __import__("math").sin(th)))
    return pts


def build_payload(kb_dir: Path) -> dict:
    topics_dir = kb_dir / "distilled" / "topics"
    slugs = [s for s in TOPICS if (topics_dir / f"{s}.md").exists()]
    centers = constellation_centers(len(slugs))

    # deterministic seed from content so layout is stable across days
    h = hashlib.sha256()
    for s in slugs:
        h.update((topics_dir / f"{s}.md").read_bytes())
    seed = int.from_bytes(h.digest()[:8], "big")

    topics_out, stars_out, edges_out = [], [], []
    star_id = 0
    for ti, slug in enumerate(slugs):
        name, color = TOPICS[slug]
        concepts = parse_topic(topics_dir / f"{slug}.md")
        rng = random.Random(seed ^ (ti * 0x9E3779B97F4A7C15))
        cx, cy, cz = centers[ti]
        # local tangent frame around center
        import math
        nx, ny, nz = cx, cy / 0.72, cz
        nl = math.sqrt(nx * nx + ny * ny + nz * nz) or 1.0
        nx, ny, nz = nx / nl, ny / nl, nz / nl
        # tangent basis
        ux, uy, uz = -nz, 0.0, nx
        ul = math.sqrt(ux * ux + uz * uz) or 1.0
        ux, uz = ux / ul, uz / ul
        vx, vy, vz = ny * uz - nz * uy, nz * ux - nx * uz, nx * uy - ny * ux

        ids = []
        n = len(concepts)
        spread = 0.16 + 0.012 * min(n, 24)
        for ci, c in enumerate(concepts):
            # sunflower disk in tangent plane + slight depth jitter
            frac = (ci + 0.5) / max(n, 1)
            rr = spread * math.sqrt(frac)
            aa = 2.399963229728653 * ci + rng.uniform(-0.2, 0.2)
            ox, oy = rr * math.cos(aa), rr * math.sin(aa)
            depth = rng.uniform(-0.05, 0.05)
            x = cx + ux * ox + vx * oy + nx * depth
            y = cy + uy * ox + vy * oy + ny * depth
            z = cz + uz * ox + vz * oy + nz * depth
            wl = math.sqrt(x * x + y * y + z * z) or 1.0
            R = 1.0
            star = {
                "id": star_id,
                "t": c["t"],
                "e": c["e"],
                "refs": c["refs"],
                "topic": ti,
                "x": round(x / wl * R, 5),
                "y": round(y / wl * R, 5),
                "z": round(z / wl * R, 5),
                "m": round(0.55 + min(len(c["refs"]), 5) * 0.09 + rng.uniform(0, 0.12), 3),
            }
            stars_out.append(star)
            ids.append(star_id)
            star_id += 1

        # chain edges in angular order around center (constellation look)
        def ang(sid):
            s = stars_out[sid]
            dx = s["x"] - cx; dy = s["y"] - cy; dz = s["z"] - cz
            return math.atan2(dx * vx + dy * vy + dz * vz, dx * ux + dy * uy + dz * uz)
        ordered = sorted(ids, key=ang)
        for a, b in zip(ordered, ordered[1:]):
            edges_out.append([a, b, ti])
        if len(ordered) > 5:
            edges_out.append([ordered[-1], ordered[0], ti])
            # a couple of chords for structure
            edges_out.append([ordered[0], ordered[len(ordered) // 2], ti])

        topics_out.append({
            "slug": slug, "name": name, "color": color,
            "cx": round(cx, 5), "cy": round(cy, 5), "cz": round(cz, 5),
            "count": n,
            "doc": f"{REPO_BLOB}/kb/distilled/topics/{slug}.md",
        })

    # related stars: same-topic neighbours by 3D distance + nearest cross-topic star
    for s in stars_out:
        others = [o for o in stars_out if o["id"] != s["id"]]
        def dist(o):
            return (o["x"] - s["x"]) ** 2 + (o["y"] - s["y"]) ** 2 + (o["z"] - s["z"]) ** 2
        same = sorted([o for o in others if o["topic"] == s["topic"]], key=dist)[:3]
        cross = sorted([o for o in others if o["topic"] != s["topic"]], key=dist)[:1]
        s["rel"] = [o["id"] for o in same + cross]

    tz = timezone(timedelta(hours=8))
    return {
        "generated": datetime.now(tz).strftime("%Y-%m-%d %H:%M"),
        "topics": topics_out,
        "stars": stars_out,
        "edges": edges_out,
        "repo": "https://github.com/luckyscript/tk-knowledge-skill",
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--kb-dir", default=os.environ.get("TK_KB_DIR", "kb"))
    ap.add_argument("--template", default="docs/star-map.template.html")
    ap.add_argument("--out", default="docs/index.html")
    args = ap.parse_args()

    root = Path(__file__).resolve().parent.parent
    kb_dir = Path(args.kb_dir)
    if not kb_dir.is_absolute():
        kb_dir = root / kb_dir
    template = root / args.template
    out = root / args.out

    payload = build_payload(kb_dir)
    html = template.read_text(encoding="utf-8")
    blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if "/*__STAR_DATA__*/null" not in html:
        print("ERROR: template placeholder /*__STAR_DATA__*/null not found", file=sys.stderr)
        return 1
    html = html.replace("/*__STAR_DATA__*/null", blob)
    out.parent.mkdir(parents=True, exist_ok=True)
    # Keep the previous generated timestamp when knowledge content is unchanged,
    # so daily rebuilds produce byte-identical output and no empty commits.
    if out.exists():
        old = out.read_text(encoding="utf-8")
        m_old = re.search(r'"generated":"([^"]+)"', old)
        if m_old and old.replace(m_old.group(1), payload["generated"], 1) == html:
            html = old
    out.write_text(html, encoding="utf-8")
    print(f"Star map built: {out}  ({len(payload['stars'])} stars / "
          f"{len(payload['topics'])} constellations / {len(payload['edges'])} links)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())