#!/usr/bin/env bash
# 一键安装并启用 MCP-MemGate 三个 systemd 常驻服务（网关 + Worker + API）
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SYSTEMD_SRC="$PROJECT_DIR/deploy/systemd"

echo "=== 复制 systemd 服务单元文件至 /etc/systemd/system ==="
cp "$SYSTEMD_SRC/mcp-memgate-gateway.service" /etc/systemd/system/
cp "$SYSTEMD_SRC/mcp-memgate-worker.service" /etc/systemd/system/
cp "$SYSTEMD_SRC/mcp-memgate-api.service" /etc/systemd/system/

systemctl daemon-reload
systemctl enable mcp-memgate-gateway mcp-memgate-worker mcp-memgate-api
systemctl restart mcp-memgate-gateway mcp-memgate-worker mcp-memgate-api

sleep 2
echo "=== 当前服务运行状态 ==="
systemctl --no-pager -l status mcp-memgate-gateway mcp-memgate-worker mcp-memgate-api || true
