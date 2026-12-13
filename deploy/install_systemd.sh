#!/usr/bin/env bash
# Idempotent Linux systemd installer for tk-knowledge-skill MCP Server.
# Usage (on server, inside cloned repo directory):
#   sudo bash deploy/install_systemd.sh
set -euo pipefail

INSTALL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SERVICE_NAME="${SERVICE_NAME:-tk-mcp}"
SERVICE_USER="${SERVICE_USER:-$(stat -c '%U' "$INSTALL_DIR" 2>/dev/null || id -un)}"
PYTHON_BIN="${PYTHON_BIN:-python3}"

echo "[tk-mcp] Install dir : $INSTALL_DIR"
echo "[tk-mcp] Service user: $SERVICE_USER"
echo "[tk-mcp] Python bin  : $PYTHON_BIN"

if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  echo "[tk-mcp] Error: $PYTHON_BIN not found. Please install Python 3.10+." >&2
  exit 1
fi

# 1. Create / update isolated virtualenv
if [ ! -x "$INSTALL_DIR/.venv/bin/python3" ]; then
  echo "[tk-mcp] Creating virtualenv at $INSTALL_DIR/.venv..."
  "$PYTHON_BIN" -m venv "$INSTALL_DIR/.venv"
fi

echo "[tk-mcp] Installing MCP dependencies..."
"$INSTALL_DIR/.venv/bin/pip" install --upgrade pip >/dev/null
"$INSTALL_DIR/.venv/bin/pip" install -r "$INSTALL_DIR/requirements-mcp.txt"

# 2. Generate .env.mcp with strong random tokens if missing
ENV_FILE="$INSTALL_DIR/.env.mcp"
if [ ! -f "$ENV_FILE" ]; then
  MCP_TOK="$("$INSTALL_DIR/.venv/bin/python3" -c 'import secrets; print("tk_mcp_" + secrets.token_urlsafe(32))')"
  ADMIN_TOK="$("$INSTALL_DIR/.venv/bin/python3" -c 'import secrets; print("tk_adm_" + secrets.token_urlsafe(32))')"
  cat > "$ENV_FILE" <<EOF
# Auto-generated MCP server environment (gitignored, chmod 600)
TK_MCP_HOST=127.0.0.1
TK_MCP_PORT=8765
TK_MCP_TOKEN=$MCP_TOK
TK_MCP_ADMIN_TOKEN=$ADMIN_TOK
# Fallback periodic git pull every 6 hours in addition to GitHub Actions webhook
TK_MCP_SYNC_INTERVAL_MINUTES=360
EOF
  chmod 600 "$ENV_FILE"
  chown "$SERVICE_USER:$SERVICE_USER" "$ENV_FILE" 2>/dev/null || true
  echo "[tk-mcp] Generated new $ENV_FILE (chmod 600)."
else
  echo "[tk-mcp] Preserving existing $ENV_FILE."
fi

# 3. Pre-build SQLite FTS5 index
echo "[tk-mcp] Warming up local SQLite FTS5 index..."
"$INSTALL_DIR/.venv/bin/python3" "$INSTALL_DIR/scripts/query.py" --kb-dir "$INSTALL_DIR/kb" rebuild
chown -R "$SERVICE_USER:$SERVICE_USER" "$INSTALL_DIR/.venv" "$INSTALL_DIR/kb/.cache" 2>/dev/null || true

# 4. Install & enable systemd unit
UNIT_TARGET="/etc/systemd/system/${SERVICE_NAME}.service"
sed \
  -e "s|__INSTALL_DIR__|$INSTALL_DIR|g" \
  -e "s|__SERVICE_USER__|$SERVICE_USER|g" \
  "$INSTALL_DIR/deploy/tk-mcp.service" > "$UNIT_TARGET"

systemctl daemon-reload
systemctl enable "$SERVICE_NAME"
systemctl restart "$SERVICE_NAME"

sleep 2
systemctl --no-pager --full status "$SERVICE_NAME" | head -n 20
echo ""
echo "[tk-mcp] Health check:"
curl -fsS http://127.0.0.1:8765/healthz && echo ""
echo "[tk-mcp] Done! Configure Nginx/1Panel/Baota using deploy/nginx-tk-mcp.conf."
