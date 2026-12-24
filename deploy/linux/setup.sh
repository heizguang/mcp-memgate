#!/usr/bin/env bash
# MCP-MemGate Linux 服务器原生 venv 环境初始化脚本（无需 Docker）
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$PROJECT_DIR"

echo "=== 1. 创建并激活 Python venv 虚拟环境 ==="
PYTHON_BIN="$(command -v python3.12 || command -v python3.11 || command -v python3)"
echo "使用 Python 解释器：$PYTHON_BIN ($("$PYTHON_BIN" --version))"
"$PYTHON_BIN" -m venv .venv
# shellcheck disable=SC1091
source .venv/bin/activate

echo "=== 2. 安装 Python 依赖 ==="
pip install --upgrade pip
pip install -r requirements.txt

echo "=== 3. 检查环境变量文件 .env ==="
if [ ! -f ".env" ]; then
    cp .env.example .env
    echo "已生成 .env 模板，请编辑填入生产环境 MySQL、Redis、Qdrant 及模型 API 密钥。"
fi

mkdir -p data/qdrant data/mem0 logs

echo "=== 初始化完成 ==="
echo "下一步部署指引："
echo "  1. 导入数据库表结构：mysql -u root -p < sql/init.sql"
echo "  2. 确认本机 redis-server 与 Qdrant 二进制服务已启动（生产多进程建议 QDRANT_MODE=server）"
echo "  3. 灌入演示数据：.venv/bin/python scripts/seed_industrial_data.py"
echo "  4. 启动 FastMCP 网关：.venv/bin/python -m app.mcp_gateway.server"
echo "  5. 启动 ARQ 异步 Worker：.venv/bin/arq app.workers.arq_worker.WorkerSettings"
echo "  6. 启动 FastAPI 主服务：.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000"
