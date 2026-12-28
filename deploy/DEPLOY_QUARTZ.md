# Quartz v4 蒸馏知识库静态站部署指南（Cloudflare Pages + Access）

本仓库在 `site/` 下集成了 **Quartz v4** 静态双链阅览站，构建时由零依赖脚本 [scripts/build_quartz_content.py](../scripts/build_quartz_content.py) 实时将 `kb/distilled/`（**13 份全景专题档案 + 24 年精华编年史 + 每日更新日志 + 总索引**）导出为带 `[[双向链接]]`、关系图谱、反向链接与全文搜索的 Obsidian Markdown，**零重复文件入库、每次 GitHub Actions 每日同步后自动重编发布**。

---

## 一、Cloudflare Pages 部署配置（约 2 分钟）

1. 登录 [Cloudflare Dashboard](https://dash.cloudflare.com/) → **Workers & Pages** → **创建（Create）** → **Pages** → **连接到 Git（Connect to Git）**。
2. 选择本仓库：`luckyscript/tk-knowledge-skill`（生产分支：`main`）。
3. 填写构建设置（**完全照填即可**）：

| 配置项 | 填写值 |
| :--- | :--- |
| **Framework preset** | `None` |
| **Root directory** | `site` |
| **Build command** | `npm run pages:build` |
| **Build output directory** | `public` |

4. 点击 **Save and Deploy**（仓库根目录与 `site/` 已内置 `.node-version` 锁定 Node `22`，Cloudflare Pages 会自动运行 Python 导出脚本并执行 `npx quartz build`，首次构建约 30–50 秒）。
5. 之后每次 GitHub Actions `Daily Sync` 向 `main` 推送更新，Cloudflare Pages 都会**自动触发增量重编部署**。

> 如需绑定自定义域名（例如 `tk-wiki.rainonpiano.com`），在 Pages 项目的 **Custom domains** 中添加即可（Cloudflare 会自动完成 DNS 解析与 SSL 证书签发）。

---

## 二、开启 Cloudflare Zero Trust Access（强烈推荐：私有访问保护）

因为本仓库为私有知识库，建议在上线后立即开启免费的 Cloudflare Access（50 用户内永久免费）：

1. 进入 Cloudflare Dashboard → **Zero Trust** → **Access** → **Applications** → **Add an application** → **Self-hosted**。
2. 添加需要保护的域名：
   - 自定义域名（如 `tk-wiki.rainonpiano.com`）
   - 若不想让默认预览域名被访问，可在 Pages 项目的 **Settings → General → Access policy** 中一键启用 **Enable access policy** 保护 `*.pages.dev`。
3. 新建访问策略（Policy）：
   - **Action**：`Allow`
   - **Include**：`Emails` → 填写你自己的邮箱（或绑定 GitHub SSO）。
4. 保存后访问站点，会先通过邮箱一次性验证码登录，登录态自动保持（默认 24 小时，可调为 1 个月）。

> 站点已内置 `robots.txt`（`Disallow: /`）并关闭了公开 RSS / Sitemap，避免搜索引擎抓取索引。

---

## 三、本地构建与预览

```bash
cd site
npm install       # 仅首次需要
npm run preview   # 自动导出 kb/distilled/ 并启动本地实时预览 http://localhost:8080
```

仅测试 Markdown 导出脚本（零 Node 依赖）：

```bash
python3 scripts/build_quartz_content.py
```

## 四、说明

- `site/content/`、`site/public/`、`site/node_modules/`、`site/.quartz-cache/` 均已加入 `.gitignore`，不会污染 Git 仓库历史。
- 站点与现有 `docs/`（星图页）及远程 MCP 服务完全独立，互不干扰。
