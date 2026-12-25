#!/usr/bin/env bash
# 一键安装并启用 MCP-MemGate 后端 systemd 常驻服务（网关 8001 + Worker + API 8002）与 Nginx 前后端分离反代（8000）
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SYSTEMD_SRC="$PROJECT_DIR/deploy/systemd"
NGINX_SRC="$PROJECT_DIR/deploy/nginx/mcp-memgate.conf"

echo "=== 1. 复制 systemd 服务单元文件至 /etc/systemd/system ==="
cp "$SYSTEMD_SRC/mcp-memgate-gateway.service" /etc/systemd/system/
cp "$SYSTEMD_SRC/mcp-memgate-worker.service" /etc/systemd/system/
cp "$SYSTEMD_SRC/mcp-memgate-api.service" /etc/systemd/system/

systemctl daemon-reload
systemctl enable mcp-memgate-gateway mcp-memgate-worker mcp-memgate-api
systemctl restart mcp-memgate-gateway mcp-memgate-worker mcp-memgate-api

echo "=== 2. 配置并重载 Nginx 前后端分离站点 (8000 -> Vue dist + API 8002) ==="
if command -v nginx >/dev/null 2>&1; then
    cp "$NGINX_SRC" /etc/nginx/sites-available/mcp-memgate
    ln -sf /etc/nginx/sites-available/mcp-memgate /etc/nginx/sites-enabled/mcp-memgate
    rm -f /etc/nginx/sites-enabled/default
    nginx -t
    systemctl enable nginx
    systemctl reload nginx || systemctl restart nginx
else
    echo "提示：未检测到 nginx，请先执行 apt-get install -y nginx 后重新运行本脚本。"
fi

sleep 2
echo "=== 当前服务运行状态 ==="
systemctl --no-pager -l status mcp-memgate-gateway mcp-memgate-worker mcp-memgate-api nginx || true
