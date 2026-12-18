---
name: tk-knowledge-base
description: Search, synthesize, and trace tombkeeper's (TK / @tombkeeper) historical Weibo posts, WeChat articles, and distilled topic dossiers. Use when the user asks about tombkeeper's viewpoints, security research advice, learning/growth methodology, mental models, historical stance evolution across years, or wants to analyze a problem through TK's frameworks.
---

# tombkeeper（TK）知识库检索与蒸馏技能

本技能用于检索、溯源并综合 tombkeeper（TK）跨越 2003–2026 年的微博、公众号（皮相专栏）及历史博客（百度空间、XFocus）内容。底层采用**纯文本真相源 + 可自动重建的 SQLite FTS5 索引**，同时支持 **远程/本地 MCP 工具** 与 **本地文件/CLI** 双通道无缝切换。

## 访问通道自动路由（MCP 优先，本地兜底）

1. **优先使用 MCP 工具（如当前会话已挂载 `tk-knowledge-base` MCP）**：
   - 若工具列表中存在 `tk_search`、`tk_timeline`、`tk_get_doc`、`tk_read_index`、`tk_read_topic`、`tk_read_archive`、`tk_stats`（或 `tk://index` / `tk://topic/{slug}` / `tk://archive/{year}` 资源），**优先直接调用 MCP 工具**——无需本地克隆或手动 `git pull`，实时命中每日自动热刷新的最新索引。
2. **自动回退本地通道（未挂载 MCP 或离线环境）**：
   - 按以下优先级定位本地知识库目录（`KB_DIR`）：
     1. CLI 参数 `--kb-dir <path>`
     2. 环境变量 `TK_KB_DIR`（多智能体共享推荐设为统一目录，如 `~/.tk-kb`）
     3. 本技能同级的 `./kb` 目录（如存在）
     4. 默认路径 `~/.tk-kb`

## 三步渐进检索策略（必须遵守）

无论走 MCP 还是本地通道，均按**从宏观到微观**的顺序检索，避免盲目全量扫描：

### 第一步：先读蒸馏总索引、专题档案或年度编年史（Tier 0）
- **宏观方法论、思维模型或某领域系统观点**（如“TK 怎么看信息获取/安全学习路线/AI 趋势”）：
  - **MCP**：先调 `tk_read_index()`，再按 slug 或中文名调 `tk_read_topic("<slug 或专题名>")`；若用户按年份回顾，调 `tk_read_archive("<YYYY>")`。
  - **本地**：先读 `$KB_DIR/distilled/INDEX.md`，再读 `$KB_DIR/distilled/topics/<slug>.md` 或 `$KB_DIR/distilled/archive/<YYYY>.md`。
- **即使当前环境无法执行 Python 也未挂载 MCP，仅靠直接读取 `distilled/` 也能完成高质量回答。**

### 第二步：精准检索原始历史证据（Tier 1 FTS5 / Tier 2 混合 RRF）
当需要核实原话、查询冷门细节、按年份筛选或对比观点演进时，调用 MCP 工具或本地 CLI：

- **MCP 对应工具**：
  - 关键词与条件检索：`tk_search(query, source?, topic?, year?, date_from?, date_to?, original_only?, min_score?, limit?)`
  - 跨 23 年观点演变时间线：`tk_timeline(query, topic?, per_year?, min_score?)`
  - 单篇完整上下文核实：`tk_get_doc(doc_id)`
  - 覆盖范围与新鲜度检查：`tk_stats()`

- **本地 CLI（零依赖，首次运行或更新后 2 秒内自动重建 `.cache/index.db`）**：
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
> - 本地模式下若提示知识库超过 24 小时未同步，可运行 `python3 scripts/query.py pull` 拉取 GitHub Actions 最新增量（或在命令加 `--auto-pull` / 设置 `TK_AUTO_PULL=1`）。
> - 本地 CLI 需要结构化数据时附加 `--json`。

#### 查询词构造（2026-12-18 医美漏检事故后新增，必须遵守）

语义向量缓存未构建时（回包 `semantic_cache_available: false`）检索是纯 FTS5 关键词匹配，词对不上就全军覆没。TK 原帖用词偏口语、具体，抽象概念词几乎必然漏检。构造 `query` 时：

1. **第一枪用具体名词**：话题里出现的实体词、行业词、口语说法原样搜（如问医美就搜「医美」，不要先搜「自我优化 外表 地位」这类抽象概念词）。概念词只作兜底。
2. **一轮搜不到不许下「他没说过」的结论**。至少再换两组词重试：一组同义词/口语变体（如医美→整容、看脸、颜值），一组机制词（如性选择、抹平、稀缺）。三组都无命中，才可说库里没找到，并说明搜过哪些词。
3. **问「最新观点」先查近几天**：用 `tk_search` 空 query + `date_from` 取最近内容，或直接搜具体名词看结果日期——TK 经常刚发过相关帖，抽象词搜不到、具体词一搜就在前排。
4. **长句拆词**：一次检索返回 0 条，将长句拆成 2–3 个核心实词重试；多词查询命中太泛时，减少词数或加 `original_only`、`date_from` 收窄。

### 第三步：核对上下文后再作答
- 微博短评高度依赖被转发原博与配图文字描述。凡是准备重点引用的帖子，如检索摘要被截断，务必先调用 `tk_get_doc("<id>")`（或本地 `query.py show <id>`）核对完整上下文。

## 回答与溯源规范（防幻觉）

1. **严格区分「TK 原话」与「AI 归纳/推演」**：直接引用时使用引号或引用块，基于其框架延伸分析时明确标明是推演。
2. **强制时间与来源标注**：每条核心论断后标注发布日期与原文链接——微博统一使用 `https://weibo.com/detail/<id>`（例如 `[2014-03-05 | weibo:3684773652218843](https://weibo.com/detail/3684773652218843)`），长文保留对应原文链接（例如 `[2026-03-08 | wechat:1Yx2n7NpIgz](https://tombkeeper.io/wechat/1Yx2n7NpIgz)`）。
3. **尊重时代语境**：不同年份（如 2007 vs 2014 vs 2026）的行业背景差异极大，禁止把早期特定语境下的发言直接当成当下绝对立场。
4. **资料不足时诚实说明**：若当前知识库未覆盖该话题或时间段（可先调 `tk_stats` / `query.py stats` 确认覆盖范围），直接告知用户，禁止自行编造 TK 的观点。

## 每日更新维护命令（仅本地维护场景）

当用户要求“同步最新内容”或“更新知识库”时：

- **已接入 GitHub Actions 云端自动更新（推荐）**：
  ```bash
  python3 scripts/query.py pull
  ```
- **在本地手动抓取、蒸馏并更新年度编年史**：
  ```bash
  # 1. 拉取近 2 天新增微博 + 最新一页公众号文章（礼貌限速、幂等合并）
  python3 scripts/sync_daily.py --days 2 --articles wechat --article-pages 1

  # 2. 增量打标、修订命中的高价值专题、更新年度编年史与 INDEX.md（需配置 TK_LLM_API_KEY 或 .env）
  python3 scripts/distill.py --mode daily --since-days 14 --limit 60
  ```
