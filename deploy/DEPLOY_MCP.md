# MCP 服务部署指南 & AI Agent 一键部署提示词

本仓库内置双模 MCP 服务端 [scripts/mcp_server.py](../scripts/mcp_server.py)，零重复逻辑复用 `storage.py` / `indexer.py` / `query.py`，支持：
- **本地 `stdio` 模式**：直接在 Claude Desktop / Cursor / Antigravity 本机进程通信；
- **云端 `Streamable HTTP` 模式**：部署到自有 Linux 服务器（`venv` + `systemd` + `Nginx` + `HTTPS`），支持 Bearer Token 鉴权、`/healthz` 健康检查与 `POST /admin/refresh` 热刷新（联动 GitHub Actions 每日自动同步）。

> **安全特性**：MCP 服务为纯只读检索/阅读服务，**无需在服务器上配置任何 LLM API Key（零 Token 消耗）**；服务器只需配置 GitHub 仓库的**只读 Deploy Key**，即使被入侵也无法写入仓库或触及大模型密钥。

---

## 一、复制即用：让 AI Agent 自动帮你部署的提示词

将下方提示词复制到 **Antigravity / Claude Code / Codex / Cursor**（替换尖括号里的占位符即可），Agent 会自动完成全流程部署与公网验收：

```markdown
请基于当前仓库 `tk-knowledge-skill` 中的 `scripts/mcp_server.py` 与 `deploy/` 配置，帮我把 tombkeeper 知识库部署为远程 Streamable HTTP MCP 服务。

### 我的环境信息
- 目标 Linux 服务器：`<SSH 别名 或 user@服务器IP>`（默认安装目录 `/opt/tk-knowledge-skill`）
- 绑定域名（可选，留空则先用 IP:80）：`<例如 tk-mcp.example.com>`（是否已解析到该服务器：`<是/否>`；如用 Cloudflare 代理请说明）
- GitHub 仓库地址（如私有库将自动配置只读 Deploy Key）：`<例如 git@github.com:你的用户名/tk-knowledge-skill.git>`

### 请严格按以下标准执行部署与验收
1. **SSH 与代码拉取**：
   - 如尚未配置 SSH 免密，先安装本机公钥并创建无明文密码的 SSH 别名；
   - 为服务器生成独立 Ed25519 密钥（`/root/.ssh/id_ed25519_tk_kb`）并以**只读 Deploy Key** 注册到 GitHub（若国内服务器直接 `git clone` 缓慢，可用本地 `git bundle` 上传解包后再关联 `origin`）。
2. **Python 隔离环境与 systemd 服务**：
   - 创建 `/opt/tk-knowledge-skill/.venv`（Ubuntu/Debian 缺 `ensurepip` 时先装对应 `python3.x-venv`），使用 `--prefer-binary` 安装 `requirements-mcp.txt`（国内主机可使用清华/阿里云 PyPI 镜像）；
   - 生成 `/opt/tk-knowledge-skill/.env.mcp`（`chmod 600`），写入高强度随机 `TK_MCP_TOKEN`（客户端鉴权）与 `TK_MCP_ADMIN_TOKEN`（热刷新鉴权），以及 `TK_MCP_SYNC_INTERVAL_MINUTES=360`；
   - 预构建 SQLite FTS5 索引，基于 `deploy/tk-mcp.service` 安装并启用 `tk-mcp.service`（仅监听 `127.0.0.1:8765`）。
3. **Nginx 反代与 HTTPS**：
   - 安装 Nginx，参考 `deploy/nginx-tk-mcp.conf` 代理 `/mcp`（务必保留 `proxy_buffering off;` 与 `proxy_read_timeout 300s;`）、`/healthz`、`/admin/refresh`，关闭默认页和 `server_tokens`；
   - 如提供了已解析域名，安装 `certbot` + `python3-certbot-nginx` 签发 Let's Encrypt 证书并开启自动续期（支持 Cloudflare Full / Full Strict）。
4. **GitHub Actions 每日热刷新联动（可选）**：
   - 将 `TK_MCP_REFRESH_URL`（`https://<域名>/admin/refresh`）与 `TK_MCP_ADMIN_TOKEN` 写入 GitHub Actions Secrets（通过管道安全写入，禁止在日志/聊天中打印明文 Token）。
5. **端到端验收**：
   - 验证 `GET /healthz` 返回 `200 OK` 且文档数完整；
   - 验证未带 Token 的 `POST /mcp` 返回 `HTTP 401`；
   - 验证带 Token 的 `POST /mcp`（调用 `tk_search`）与 `POST /admin/refresh` 均返回 `HTTP 200`；
   - **安全要求**：全程不要在输出或聊天记录中打印 `TK_MCP_TOKEN`、`TK_MCP_ADMIN_TOKEN` 或 SSH 密码，最后只告诉我如何在本地终端自行查看 `.env.mcp` 以及客户端接入 JSON 模板。
```

---

## 二、客户端接入模板

### 1. 远程 Streamable HTTP MCP（推荐，多设备通用）
先在本地终端查看服务器自动生成的 Token（切勿粘贴进公开仓库）：
```bash
ssh <你的服务器别名> 'cat /opt/tk-knowledge-skill/.env.mcp'
```

在 Antigravity / Claude / Cursor / Cherry Studio / Dify 中添加：
```json
{
  "mcpServers": {
    "tk-knowledge-base": {
      "url": "https://<你的域名>/mcp",
      "headers": {
        "Authorization": "Bearer <你的 TK_MCP_TOKEN>"
      }
    }
  }
}
```

### 2. 本地 `stdio` MCP（零服务器，单机离线可用）
```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-mcp.txt
```
客户端配置：
```json
{
  "mcpServers": {
    "tk-knowledge-base": {
      "command": "/path/to/tk-knowledge-skill/.venv/bin/python3",
      "args": [
        "/path/to/tk-knowledge-skill/scripts/mcp_server.py",
        "--transport", "stdio",
        "--kb-dir", "/path/to/tk-knowledge-skill/kb"
      ]
    }
  }
}
```

---

## 三、暴露的 MCP 原语清单

- **Tools（7 个）**：`tk_search`、`tk_timeline`、`tk_get_doc`、`tk_read_index`、`tk_read_topic`、`tk_read_archive`、`tk_stats`
- **Resources（3 类）**：`tk://index`、`tk://topic/{slug}`、`tk://archive/{year}`
- **Prompts（1 个）**：`tk_analyze(question)`（按 TK 思维模型框架自动分步检索并溯源分析）

## 四、开启 Tier-2 语义混合检索（可选，FTS5 + 向量 RRF）

默认部署仅启用 Tier-1 SQLite FTS5 词法检索（零 API Key、零费用）。如需解决同义词/跨表述召回（例如搜「医美」召回写着「玻尿酸/整形/肉毒素」的原帖），可在服务器上按以下 3 步开启语义混合检索：

1. **在 `/opt/tk-knowledge-skill/.env.mcp` 追加 Embedding 配置**（注意：阿里云百炼 Token Plan 通常不含向量模型，需使用普通百炼按量 Key 或任意 OpenAI 兼容 `/embeddings` 接口）：
   ```env
   TK_EMBED_PROVIDER=bailian
   TK_EMBED_API_KEY=sk-你的普通百炼Key
   TK_EMBED_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
   TK_EMBED_MODEL=text-embedding-v4
   TK_EMBED_DIM=512
   TK_EMBED_MIN_SCORE=3
   ```
2. **首次增量构建向量缓存到 `kb/.cache/`**（支持每 50 批自动断点落盘，可先加 `--dry-run` 预估条数）：
   ```bash
   # 预估（零费用）
   /opt/tk-knowledge-skill/.venv/bin/python3 /opt/tk-knowledge-skill/scripts/embeddings.py --kb-dir /opt/tk-knowledge-skill/kb --min-score 3 --dry-run
   # 正式构建（约 1.1 万篇高价值帖，百炼 text-embedding-v4 一次性仅约 ¥1.1~1.5 元）
   /opt/tk-knowledge-skill/.venv/bin/python3 /opt/tk-knowledge-skill/scripts/embeddings.py --kb-dir /opt/tk-knowledge-skill/kb --min-score 3
   ```
3. **重启服务生效**：
   ```bash
   systemctl restart tk-mcp
   curl -fsS http://127.0.0.1:8765/healthz   # 确认 semantic_cache_available: true
   ```
   > 首次建库完成后，后续每天 GitHub Actions 调用 `POST /admin/refresh`（以及 6 小时兜底刷新）都会**自动增量嵌入当天新增的几条新帖**，无需额外配置定时任务；MCP `tk_search` 回包会自动升级为 `mode: hybrid_rrf(fts5_strict+vec)`。

## 五、日常运维速查

```bash
# 查看服务状态与实时日志
systemctl status tk-mcp
journalctl -u tk-mcp -f

# 手动触发热同步与索引重建（零停机）
set -a && . /opt/tk-knowledge-skill/.env.mcp && set +a
curl -fsS -X POST http://127.0.0.1:8765/admin/refresh -H "Authorization: Bearer $TK_MCP_ADMIN_TOKEN"

# 重启服务（升级 scripts/mcp_server.py 后）
systemctl restart tk-mcp
```
