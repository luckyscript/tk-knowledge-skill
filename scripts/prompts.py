"""Prompt templates and controlled topic taxonomy for two-stage content distillation."""

from __future__ import annotations

import json
from typing import Any, Optional

from .schema import Document, TagRecord

TOPIC_TAXONOMY: dict[str, str] = {
    "网络安全与漏洞研究": "security-research",
    "AI与大模型": "ai-llm",
    "学习方法与个人成长": "learning-growth",
    "思维模型与认知": "mental-models",
    "信息管理与阅读": "information-management",
    "工程技术与架构": "engineering-tech",
    "医学与健康": "medicine-health",
    "经济商业与投资": "economics-business",
    "历史人文与哲学": "history-humanities",
    "社会观察与公共议题": "society-observation",
    "生活与消费防坑": "life-consumer",
    "国际与地缘政治": "geopolitics",
    "其他": "misc",
}


def topic_to_slug(topic: str) -> str:
    return TOPIC_TAXONOMY.get(topic, "misc")


def build_tag_prompt(docs: list[Document]) -> tuple[str, str]:
    """Build (system_prompt, user_prompt) for Stage-1 batch triage & tagging."""
    taxonomy_list = "、".join(TOPIC_TAXONOMY.keys())
    system_prompt = (
        "你是 tombkeeper（TK）知识库的数据策展与信息蒸馏助手。"
        "你的任务是对一批微博或文章做客观、克制的降噪打分与结构化标注。\n\n"
        "评分标准（value_score，1-5 整数）：\n"
        "- 5：系统性方法论、深度洞察、长文干货或跨年代依然成立的第一性原理。\n"
        "- 4：有明确观点、反直觉判断、实用经验、防坑准则或高价值技术/行业分析。\n"
        "- 3：有一定信息量的时事点评、知识点科普或值得检索的推荐/书影评。\n"
        "- 2：简短情绪表态、纯转发无实质增量、或高度依赖当时语境的碎片评论。\n"
        "- 1：纯闲聊、抖机灵、无实质知识沉淀的日常水贴。\n\n"
        f"可选主题词表（严格从中挑选 1-2 个）：{taxonomy_list}\n\n"
        "严格输出 JSON 数组，不要输出 Markdown 代码块之外的任何解释。每个元素必须包含：\n"
        '{"id": "...", "value_score": 1-5, "topics": ["主题1"], "entities": ["人名/书名/技术/CVE等最多5个"], '
        '"takeaway": "不超过60字的一句话核心提炼，忠实于原意，禁止脑补"}'
    )

    items: list[dict[str, Any]] = []
    for d in docs:
        context = d.full_context
        if len(context) > 1600:
            context = context[:1600] + "\n...(长文截断)"
        items.append(
            {
                "id": d.id,
                "source": d.source,
                "published_at": d.published_at,
                "is_original": d.is_original,
                "retweet_by_tk_count": max(d.retweet_by_tk_count, d.quoted_retweet_by_tk_count),
                "content": context,
            }
        )

    user_prompt = (
        "请对以下条目逐一标注，返回严格 JSON 数组（顺序和 id 必须与输入一一对应）：\n\n"
        + json.dumps(items, ensure_ascii=False, indent=2)
    )
    return system_prompt, user_prompt


def build_compile_topic_prompt(
    topic_name: str,
    entries: list[tuple[Document, Optional[TagRecord]]],
    existing_markdown: Optional[str] = None,
) -> tuple[str, str]:
    """Build (system_prompt, user_prompt) for Stage-2 Topic Dossier compilation or incremental update."""
    system_prompt = (
        "你是 tombkeeper（TK）思想知识库的专题主编。"
        "你要将同一主题下跨越不同年代的高价值原始记录，蒸馏成一份高密度、结构化、严格可溯源的 Markdown 专题手册。\n\n"
        "硬性写作规范：\n"
        "1. 严禁幻觉与过度外推：每条核心论断或观点提炼，必须在句末附带原始溯源标记，格式为 `[YYYY-MM-DD | id]`。\n"
        "2. 区分原话与归纳：引用原话使用 Markdown 引用块 `>`，概括归纳则客观中立。\n"
        "3. 保留时间维度：如果同一议题在不同年份观点有补充或变化，在“观点演进时间线”中明确体现。\n"
        "4. 结构固定包含以下二级标题：\n"
        "   - `## 专题导览`（3-5 句话总结 TK 在该领域最核心的底层视角）\n"
        "   - `## 核心方法论与第一性原理`（分条提炼，带溯源标记）\n"
        "   - `## 关键观点与反直觉洞察`（带溯源标记）\n"
        "   - `## 观点演进时间线`（按年份倒序或正序梳理关键节点）\n"
        "   - `## 经典原话摘录`（保留最具代表性的 3-8 条原话及链接）\n"
        "5. 直接输出完整 Markdown，第一行以 `# <专题名>` 开头。"
    )

    records_text: list[str] = []
    for doc, tag in sorted(entries, key=lambda pair: pair[0].published_at):
        snippet = doc.full_context
        if len(snippet) > 1800:
            snippet = snippet[:1800] + "\n...(长文节选)"
        takeaway = f" | 预提炼：{tag.takeaway}" if (tag and tag.takeaway) else ""
        records_text.append(
            f"### [{doc.published_at} | {doc.id}] ({doc.source}, 原创={doc.is_original}{takeaway})\n"
            f"URL: {doc.url}\n{snippet}"
        )

    materials = "\n\n---\n\n".join(records_text)
    if existing_markdown:
        user_prompt = (
            f"以下是专题「{topic_name}」当前的蒸馏手册：\n\n"
            f"```markdown\n{existing_markdown}\n```\n\n"
            f"以下是新增的高价值原始素材：\n\n{materials}\n\n"
            "请以**增量修订**方式融合新素材：保留原有已验证内容与溯源标记，补充新观点、更新时间线与原话摘录，输出更新后的完整 Markdown。"
        )
    else:
        user_prompt = (
            f"请基于以下素材，编写专题「{topic_name}」的首版蒸馏手册：\n\n{materials}"
        )
    return system_prompt, user_prompt
