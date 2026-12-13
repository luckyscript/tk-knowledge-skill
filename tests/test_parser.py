"""Unit tests for the zero-dependency tombkeeper.io SSR HTML parser."""

from __future__ import annotations

import unittest

from scripts.adapters.tombkeeper_io import (
    parse_article_detail_html,
    parse_article_list_html,
    parse_weibo_feed_html,
)

SAMPLE_WEIBO_FEED_HTML = """
<!doctype html><html><body>
<article class="mt-4"><div class="mt-5 leading-6"><div class="group bg-white rounded-xl p-5 border">
  <div class="flex items-start justify-between gap-4 mb-3">
    <div class="min-w-0 flex-1">
      <a href="https://weibo.com/u/1401527553">tombkeeper</a>
      <div class="flex"><span class="whitespace-nowrap">2026-12-06 16:02</span></div>
    </div>
    <div class="inline-flex"><a href="https://weibo.com/detail/5373158047613798">orig</a></div>
  </div>
  <div class="text-zinc-800 leading-relaxed"><div class="relative"><span class="align-bottom">
    <span class="prose prose-zinc inline"><a href="https://s.weibo.com/weibo?q=test">#纽约因华人厨师遇害爆发大规模游行#</a> 美国华人的政治权利和我们也息息相关。</span>
  </span></div></div>
  <div class="mt-3 rounded-xl border border-dashed p-4"><div>
    <h4>图片描述 by gemini-3-flash-preview</h4>
    <p class="text-sm">图一：一张微信聊天截图，讨论信息获取方法。</p>
  </div></div>
  <div class="mt-4 pt-3 border-t"><a href="/weibo/5373158047613798">详情</a></div>
</div></div></article>

<article class="mt-4"><div class="mt-5 leading-6"><div class="group bg-white rounded-xl p-5 border">
  <div class="flex items-start justify-between gap-4 mb-3">
    <div class="min-w-0 flex-1">
      <a href="https://weibo.com/u/1401527553">tombkeeper</a>
      <div class="flex"><span class="whitespace-nowrap">2026-12-06 12:43</span></div>
    </div>
    <div class="inline-flex"><a href="https://weibo.com/detail/5373107902611895">orig</a></div>
  </div>
  <div class="text-zinc-800 leading-relaxed"><div class="relative"><span class="align-bottom">
    <span class="prose prose-zinc inline">#央视起底速成疗愈师生意经# //@tombkeeper:#女子上心灵疗愈课程狂花20万#</span>
  </span></div></div>
  <div class="mt-4 p-4 rounded-lg bg-zinc-50 border">
    <div class="flex items-start justify-between gap-4 mb-3">
      <div class="min-w-0 flex-1">
        <a href="https://weibo.com/u/1401527553">tombkeeper</a>
        <div class="flex">
          <span class="whitespace-nowrap">2025-08-20 12:47</span>
          <span class="inline-flex whitespace-nowrap">被tk转发4次</span>
        </div>
      </div>
      <div class="inline-flex"><a href="https://weibo.com/detail/5201699305686177">orig</a></div>
    </div>
    <div class="text-zinc-800 leading-relaxed"><div role="link"><div class="relative">
      <span class="prose prose-zinc inline">教你们一个省钱的诀窍。任何时候，只要看到“疗愈”两个字，赶紧躲着走。</span>
    </div></div></div>
  </div>
  <div class="mt-4 pt-3 border-t"><a href="/weibo/5373107902611895">详情</a></div>
</div></div></article>

<nav aria-label="分页导航">
  <a href="/?page=2">2</a>
  <a href="/?page=6808">6808</a>
  <a aria-label="下一页" href="/?page=2">next</a>
</nav>
</body></html>
"""

SAMPLE_WECHAT_LIST_HTML = """
<html><body>
<article class="mt-4"><div class="group bg-white rounded-xl p-5 border">
  <div class="flex items-start justify-between gap-4">
    <div class="min-w-0 flex-1">
      <h3>掌控信息，而不是被信息掌控</h3>
      <p>2026-03-08</p>
    </div>
    <div class="inline-flex">
      <a href="https://mp.weixin.qq.com/s/JXdCeL4UeegOmabJiGHXwQ" aria-label="打开原文链接">src</a>
    </div>
  </div>
  <div class="mt-4 text-zinc-800 leading-relaxed"><div>
    <span class="prose inline">有人问现在应该怎么接收信息。</span>
    <button type="button">展开</button>
  </div></div>
  <div class="mt-4 pt-3 border-t"><a href="/wechat/1Yx2n7NpIgz">阅读全文</a></div>
</div></article>
<nav aria-label="分页导航">
  <a href="/wechat?page=14">14</a>
  <a aria-label="下一页" href="/wechat?page=2">next</a>
</nav>
</body></html>
"""

SAMPLE_WECHAT_DETAIL_HTML = """
<html><body><main>
<header>
  <h1>掌控信息，而不是被信息掌控</h1>
  <div><span>2026-03-08</span><a href="https://mp.weixin.qq.com/s/JXdCeL4UeegOmabJiGHXwQ">链接</a></div>
</header>
<article><div>
  <p class="prose">有人问现在应该怎么接收信息。</p>
  <div class="rounded-xl border border-dashed p-4">
    <h4>图片描述 by gemini-3-flash-preview</h4>
    <p>一位身穿白大褂的男子正侧身对着墙上的投影进行讲解。</p>
  </div>
  <p class="prose">互连网时代之前，获取信息是比较困难的。</p>
</div></article>
</main></body></html>
"""


class TestTombkeeperParser(unittest.TestCase):
    def test_parse_weibo_feed_original_and_repost(self) -> None:
        docs, has_next, max_page = parse_weibo_feed_html(SAMPLE_WEIBO_FEED_HTML)
        self.assertTrue(has_next)
        self.assertEqual(max_page, 6808)
        self.assertEqual(len(docs), 2)

        first = docs[0]
        self.assertEqual(first.id, "weibo:5373158047613798")
        self.assertEqual(first.published_at, "2026-12-06 16:02")
        self.assertTrue(first.is_original)
        self.assertTrue(first.has_images)
        self.assertIn("微信聊天截图", first.image_desc or "")
        self.assertEqual(first.url, "https://weibo.com/detail/5373158047613798")
        self.assertEqual(first.source_url, "https://weibo.com/detail/5373158047613798")

        second = docs[1]
        self.assertEqual(second.id, "weibo:5373107902611895")
        self.assertEqual(second.url, "https://weibo.com/detail/5373107902611895")
        self.assertFalse(second.is_original)
        self.assertEqual(second.quoted_author, "tombkeeper")
        self.assertEqual(second.quoted_at, "2025-08-20 12:47")
        self.assertEqual(second.quoted_id, "5201699305686177")
        self.assertEqual(second.quoted_retweet_by_tk_count, 4)
        self.assertIn("疗愈", second.quoted_body or "")

    def test_parse_wechat_list_and_detail(self) -> None:
        items, has_next, max_page = parse_article_list_html(SAMPLE_WECHAT_LIST_HTML, section="wechat")
        self.assertTrue(has_next)
        self.assertEqual(max_page, 14)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].id, "wechat:1Yx2n7NpIgz")
        self.assertEqual(items[0].title, "掌控信息，而不是被信息掌控")
        self.assertTrue(items[0].is_truncated)

        full = parse_article_detail_html(
            SAMPLE_WECHAT_DETAIL_HTML,
            section="wechat",
            raw_id="1Yx2n7NpIgz",
            url="https://tombkeeper.io/wechat/1Yx2n7NpIgz",
            fallback_doc=items[0],
        )
        self.assertFalse(full.is_truncated)
        self.assertTrue(full.has_images)
        self.assertIn("一位身穿白大褂的男子", full.image_desc or "")
        self.assertIn("互连网时代之前", full.body)
        self.assertEqual(full.source_url, "https://mp.weixin.qq.com/s/JXdCeL4UeegOmabJiGHXwQ")


if __name__ == "__main__":
    unittest.main()
