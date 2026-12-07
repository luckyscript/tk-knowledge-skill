---
name: tk-knowledge-base
description: Search, synthesize, and trace tombkeeper's (TK / @tombkeeper) historical Weibo posts, WeChat articles, and distilled topic dossiers. Use when the user asks about tombkeeper's viewpoints, security research advice, learning/growth methodology, mental models, historical stance evolution across years, or wants to analyze a problem through TK's frameworks.
---

# tombkeeper（TK）知识库检索与蒸馏技能

本技能用于检索、溯源并综合 tombkeeper（TK）跨越 2003–2026 年的微博、公众号（皮相专栏）及历史博客内容。底层采用**纯文本真相源 + 可自动重建的本地 SQLite FTS5 索引**，无需配置外部数据库即可跨智能体复用。

## 数据目录解析规则

脚本按以下优先级定位知识库目录（`KB_DIR`）：
1. CLI 参数 `--kb-dir <path>`
2. 环境变量 `TK_KB_DIR`（推荐在多智能体共享场景中设为统一目录，如 `~/.tk-kb`）
3. 本技能同级的 `./kb` 目录（如存在）
4. 默认路径 `~/.tk-kb`

## 三步渐进检索策略（必须遵守）

回答用户问题时，按从宏观到微观的顺序检索，避免盲目全量扫描：

### 第一步：先读蒸馏总索引与专题手册（Tier 0，零代码依赖）
- 遇到宏观方法论、思维模型或领域系统观点类问题（例如“TK 怎么看信息获取/安全学习路线/AI 趋势”），先读取 `$KB_DIR/distilled/INDEX.md`。
- 根据索引定位对应的专题文档 `$KB_DIR/distilled/topics/<slug>.md` 并阅读核心论断与演进脉络。
- **即使当前运行环境无法执行 Python，仅靠直接读取 `distilled/` 也能完成高质量回答。**

### 第二步：调用 CLI 检索原始历史证据（Tier 1 FTS5 / Tier 2 混合 RRF）
当需要核实原话、查询冷门话题、按年份筛选或对比观点演进时，运行本技能自带的零依赖检索脚本（首次运行或数据更新后会自动在 2 秒内重建 `.cache/index.db`；若本地存在语义向量缓存且配置了 Embedding Key，会自动升级为 FTS5 + 向量 RRF 混合检索）：

```bash
# 关键词 / 混合语义检索（支持时间区间、来源、原创、信息密度、自动拉新）
python3 scripts/query.py search "信息掌控" --limit 10
python3 scripts/query.py search "安全 学习" --source wechat --limit 5
python3 scripts/query.py search "AI" --from 2024-01-01 --original-only --min-score 3
python3 scripts/query.py search "个人护城河" --semantic auto --auto-pull

# 跨年份观点演进时间线（覆盖 2003 焦点博客 ~ 2026 微博/公众号）
python3 scripts/query.py timeline "AI" --per-year 3

# 查看单条记录的完整上下文（含被转发原博与配图描述）
python3 scripts/query.py show "weibo:5373107902611895"

# 查看知识库覆盖范围、新鲜度与向量缓存状态
python3 scripts/query.py stats
```

> 提示：
> - 若输出中提示知识库已超过 24 小时未同步，可运行 `python3 scripts/query.py pull` 拉取 GitHub Actions 最新纯文本增量（或在命令加 `--auto-pull` / 设置 `TK_AUTO_PULL=1`）。
> - 若一次检索返回 0 条，请将长句拆成 2–3 个核心实词重试。需要结构化数据时附加 `--json`。

### 第三步：核对上下文后再作答
- 微博短评高度依赖被转发原博与配图文字描述。凡是准备重点引用的帖子，如搜索摘要被截断，务必先调用 `query.py show <id>` 核对完整上下文。

## 回答与溯源规范（防幻觉）

1. **严格区分「TK 原话」与「AI 归纳」**：直接引用时使用引号或引用块，综合提炼时明确说明是归纳总结。
2. **强制时间与来源标注**：每条核心论断后标注发布年份/日期与原帖链接，例如 `[2026-03-08 | wechat:1Yx2n7NpIgz](https://tombkeeper.io/wechat/1Yx2n7NpIgz)`。
3. **尊重时代语境**：不同年份（如 2014 vs 2026）的行业背景差异极大，禁止把早期特定语境下的发言直接当成当下绝对立场。
4. **资料不足时诚实说明**：若当前知识库未覆盖该话题或时间段（可先 `query.py stats` 确认覆盖范围），直接告知用户，并提示可通过 `sync_daily.py` 增量补充数据，禁止自行编造 TK 的观点。

## 每日更新维护命令

当用户要求“同步最新内容”或“更新知识库”时：

- **若已接入 GitHub Actions 云端自动更新（推荐）**：只需拉取纯文本增量并自动刷新本地索引：
  ```bash
  python3 scripts/query.py pull
  ```
- **若需在本地手动抓取并蒸馏**：
  ```bash
  # 1. 拉取近 2 天新增微博 + 最新一页公众号文章（礼貌限速、幂等合并）
  python3 scripts/sync_daily.py --days 2 --articles wechat --article-pages 1

  # 2. 增量打标、局部修订命中的专题手册并更新今日日志（需配置 TK_LLM_API_KEY）
  python3 scripts/distill.py --mode daily
  ```
