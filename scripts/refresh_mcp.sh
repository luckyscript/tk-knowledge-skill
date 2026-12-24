#!/usr/bin/env bash
set -euo pipefail
if [ -n "$TK_MCP_REFRESH_URL" ] && [ -n "$TK_MCP_ADMIN_TOKEN" ]; then
  echo "Notifying remote MCP server to pull & rebuild FTS5 index..."
  CURL_ARGS=(-fsS -m 60 -X POST "$TK_MCP_REFRESH_URL" -H "Authorization: Bearer $TK_MCP_ADMIN_TOKEN" -H "User-Agent: tk-kb-daily-sync/1.0")
  if [ -n "$TK_MCP_ORIGIN_IP" ]; then
    HOST="$(python3 -c 'import os, urllib.parse; print(urllib.parse.urlparse(os.environ["TK_MCP_REFRESH_URL"]).hostname or "")')"
    if [ -n "$HOST" ]; then
      CURL_ARGS+=(--resolve "${HOST}:443:${TK_MCP_ORIGIN_IP}")
    fi
  fi
  if ! curl "${CURL_ARGS[@]}"; then
    echo "::warning::Remote MCP hot-refresh webhook failed; server will still self-sync on its periodic schedule."
    exit 1
  fi
  echo ""
else
  echo "Remote MCP refresh webhook not configured; skipping."
fi
