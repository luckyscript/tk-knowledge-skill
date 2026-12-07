# tk-knowledge-skill

面向 `https://tombkeeper.io/` 的**跨智能体 AI 知识库 Skill**（兼容 Antigravity、Claude Code、Cursor、Codex、OpenClaw 等）。

## 核心特性

- **零依赖开箱即用**：采集解析、纯文本存储、SQLite FTS5 中文检索引擎、OpenAI 兼容 / Gemini 蒸馏客户端全部仅使用 **Python 3.10+ 标准库**，无需 `pip install`。
- **零数据迁移痛点（纯文本真相源 + 可重建本地索引）**：
  - Git 只追踪纯文本：`raw/weibo/YYYY-MM.jsonl`（按月分片、确定性排序）、`raw/articles/{wechat,baidu,xfocus}/*.md`、`meta/tags/*.jsonl`、`distilled/*.md`。
  - SQLite 索引（`.cache/index.db`）不入库、不迁移；换机器或 `git pull` 后，首次运行 `query.py` 在 **2 秒内自动重建**。
- **三层优雅降级**：
  - **Tier 0（纯读文件 Agent）**：无需 Python，直接读 `distilled/INDEX.md` 与 `distilled/topics/*.md`。
  - **Tier 1（标准库 FTS5）**：`query.py` 提供中文精确短语 + BM25 + 时间范围 + 原创/自转权重检索与跨年时间线。
  - **Tier 2（可选语义增强）**：如需向量检索，可在 `.cache/` 放置轻量 NumPy `float16` 矩阵缓存。
- **礼貌与合规优先**：严格遵守 `tombkeeper.io/robots.txt`（默认不批量抓取 `/weibo/` 详情页），内置请求间隔限速，并提供 `--import-file` 离线导入通道。

---

## 目录结构

```text
tk-knowledge-skill/
├── SKILL.md                        # 跨智能体标准 Skill 定义
├── scripts/
│   ├── schema.py                   # 统一数据模型与 TK_KB_DIR 路径解析
│   ├── storage.py                  # 纯文本真相源读写（JSONL + Markdown）
│   ├── indexer.py                  # 本地派生 SQLite FTS5 索引（CJK 分词 + 指纹自愈）
│   ├── embeddings.py               # Tier 2 轻量语义向量索引（NumPy float16 / 纯标准库回退）
│   ├── query.py                    # Agent 检索 CLI（FTS5+RRF / timeline / show / pull / 新鲜度检查）
│   ├── sync_daily.py               # 每日增量同步与离线导入
│   ├── backfill.py                 # 断点续传历史回填（按月倒推微博 + 百度空间/焦点博客）
│   ├── prompts.py                  # 受控主题词表与 Map-Reduce 分层蒸馏 Prompt
│   ├── distill.py                  # 两阶段 + Map-Reduce 分层 LLM 蒸馏
│   └── adapters/
│       ├── base.py                 # 可插拔数据源抽象接口
│       └── tombkeeper_io.py        # tombkeeper.io SSR + Next.js RSC 零依赖解析器
├── .github/workflows/
│   ├── daily-sync.yml              # 每日 08:00 增量同步与蒸馏
│   └── backfill-history.yml        # 历史回填工作流（支持手动按需或开关每日温和倒推）
└── kb/                             # 本地知识库目录（也可外置到 ~/.tk-kb）
    ├── raw/                        # 原始归档（Git 追踪）
    ├── meta/                       # LLM 打标结果与同步状态（Git 追踪）
    ├── distilled/                  # 蒸馏专题手册与每日日志（Git 追踪）
    └── .cache/                     # 本地派生 SQLite 缓存（.gitignore）
```

---

## 快速上手（MVP）

### 1. 首次拉取小规模数据（无需 API Key）

```bash
# 同步最近 7 天微博 + 最新 5 篇公众号长文（自动构建本地 FTS5 索引）
python3 scripts/sync_daily.py --kb-dir ./kb --days 7 --articles wechat --article-pages 1

# 生成/刷新 Tier-0 总索引
python3 scripts/distill.py --kb-dir ./kb --mode index-only
```

### 2. 检索测试

```bash
python3 scripts/query.py --kb-dir ./kb stats
python3 scripts/query.py --kb-dir ./kb search "信息" --limit 5
python3 scripts/query.py --kb-dir ./kb timeline "安全"
```

### 3. 运行两阶段内容蒸馏

内置 **阿里云百炼（DashScope）** 原生预设，同时支持 **OpenAI 兼容接口**（OpenAI / DeepSeek / OpenRouter / OneAPI）与 **Google Gemini 原生接口**：

```bash
# 示例 A：阿里云百炼（最简：只需设 DASHSCOPE_API_KEY 即可自动命中百炼预设！）
export DASHSCOPE_API_KEY="sk-..."
# 可选覆盖（默认 endpoint 为 https://dashscope.aliyuncs.com/compatible-mode/v1，默认模型 qwen-turbo / qwen-plus）：
# export TK_LLM_PROVIDER=bailian
# export TK_LLM_BASE_URL="https://dashscope-intl.aliyuncs.com/compatible-mode/v1"  # 如为新加坡国际站 Key
# export TK_LLM_MODEL_FAST=qwen-turbo
# export TK_LLM_MODEL_STRONG=qwen-plus   # 或 qwen-max / qwen3-max

# 示例 B：其他 OpenAI 兼容接口（如 DeepSeek）
# export TK_LLM_PROVIDER=openai
# export TK_LLM_BASE_URL=https://api.deepseek.com/v1
# export TK_LLM_API_KEY="sk-..."
# export TK_LLM_MODEL_FAST=deepseek-chat
# export TK_LLM_MODEL_STRONG=deepseek-reasoner

# 示例 C：Google Gemini 原生接口
# export TK_LLM_PROVIDER=gemini
# export TK_LLM_API_KEY="AIza..."
# export TK_LLM_MODEL_FAST=gemini-2.5-flash
# export TK_LLM_MODEL_STRONG=gemini-2.5-pro

# 先预估工作量（不花钱、不调接口）
python3 scripts/distill.py --kb-dir ./kb --mode daily --dry-run

# 正式执行：增量打标 -> 编译/修订命中的高价值专题 -> 生成每日日志 -> 刷新 INDEX.md
python3 scripts/distill.py --kb-dir ./kb --mode daily
```

---

## GitHub Actions 每日自动更新配置指南（推荐）

推荐将本仓库推送为你自己的 **Private（私有）GitHub 仓库**，由 GitHub Actions 每天北京时间 08:00 自动增量同步、蒸馏并 commit 纯文本变更，所有本地设备与 AI 智能体只需 `git pull` 即可共享最新知识库。

1. **初始化并推送私有仓库**：
   ```bash
   cd /Users/kay/.gemini/antigravity/scratch/tk-knowledge-skill
   git init -b main
   git add .
   git commit -m "feat: initial tk-knowledge-skill MVP"
   git remote add origin git@github.com:<你的用户名>/tk-knowledge-skill.git
   git push -u origin main
   ```
2. **配置仓库 Secrets & Variables**（`Settings → Secrets and variables → Actions`）：
   - **阿里云百炼最简配置**：只需添加一个 Repository secret `DASHSCOPE_API_KEY`（值填百炼控制台的 `sk-...`），即可自动使用百炼端点（`https://dashscope.aliyuncs.com/compatible-mode/v1`）与 `qwen-turbo` / `qwen-plus`！
     - 如使用**新加坡国际站**或**百炼业务空间专属域名**，可在 Variables 中补充 `TK_LLM_BASE_URL`；如需更换模型（如 `qwen-max`），补充 `TK_LLM_MODEL_FAST` / `TK_LLM_MODEL_STRONG`。
   - **其他模型通用配置**：
     - **Secret**：`TK_LLM_API_KEY`（不填则自动降级为仅同步原文 + 刷新 `INDEX.md`）
     - **Variables**（按需）：`TK_LLM_PROVIDER`（`bailian` / `openai` / `gemini`）、`TK_LLM_BASE_URL`、`TK_LLM_MODEL_FAST`、`TK_LLM_MODEL_STRONG`
3. **手动触发首次验证 / 批量回填**：
   - 打开 GitHub 仓库的 **Actions → Daily Sync & Distill tombkeeper KB → Run workflow**；
   - 表单支持自定义 `days`（如 `30`）、`article_pages`（如 `14` 拉完皮相专栏全部 69 篇）和 `distill_mode`（`daily` / `tag` / `compile` / `index-only`）；
   - 运行完成后可在当次 Run 的 **Summary** 页直接查看知识库总条数、时间跨度与专题数量。
4. **本地跨智能体共享与一键同步**：
   ```bash
   # 将 Skill 软链到你常用的各 AI 智能体目录
   ln -s /path/to/tk-knowledge-skill ~/.gemini/antigravity/skills/tk-knowledge-base
   ln -s /path/to/tk-knowledge-skill ~/.claude/skills/tk-knowledge-base

   # 任意设备一键拉取 GitHub Actions 最新纯文本增量并秒级刷新本地 FTS5 索引
   python3 /path/to/tk-knowledge-skill/scripts/query.py pull

   # 如希望超过 24 小时未同步时查询自动拉取（离线自动降级不报错）
   export TK_AUTO_PULL=1
   ```

---

## 历史回填与 Tier 2 语义混合检索

### 1. 历史数据回填（百度空间 / 焦点博客 / 历史微博按月倒推）
- **GitHub Actions 一键回填**：进入 **Actions → Historical Backfill tombkeeper KB → Run workflow**：
  - `target` 可选 `xfocus`（焦点博客 73 篇 / 15 页）、`baidu`（百度空间 164 篇 / 33 页）、`weibo`（按月倒推历史微博，默认 `original_only=true`）或 `all`；
  - 如需每天北京时间 10:00 自动温和往前多回填 1 个月历史微博（直到 `stop_month` 自动停止），在仓库 Variables 添加 `TK_BACKFILL_ENABLED=true`（可选 `TK_BACKFILL_STOP_MONTH=2025-01`）。
- **本地命令行回填**：
  ```bash
  python3 scripts/backfill.py --kb-dir ./kb --target xfocus --pages-per-run 15
  python3 scripts/backfill.py --kb-dir ./kb --target baidu --pages-per-run 12
  python3 scripts/backfill.py --kb-dir ./kb --target weibo --months 1 --stop-month 2025-01 --original-only
  ```

### 2. 开启 Tier 2 轻量语义混合检索（FTS5 + RRF）
无需 Milvus / Chroma / `sqlite-vec`，本地增量缓存仅占几十 MB，支持百炼 `text-embedding-v3` 或任何 OpenAI 兼容 `/embeddings` 接口（如 Ollama 本地 `bge-m3`）：

```bash
export TK_EMBED_API_KEY="sk-..."          # 若与对话 Key 不同可单独指定（如普通百炼 Key）
export TK_EMBED_BASE_URL="https://dashscope.aliyuncs.com/compatible-mode/v1"
export TK_EMBED_MODEL="text-embedding-v3"
export TK_EMBED_DIM=512

# 增量生成高价值文档（value_score >= 3）的向量缓存到 kb/.cache/
python3 scripts/embeddings.py --kb-dir ./kb --min-score 3

# 之后 query.py search 会自动启用 FTS5 + 向量 RRF 融合排序
python3 scripts/query.py search "如何建立个人不可替代性" --kb-dir ./kb
```
