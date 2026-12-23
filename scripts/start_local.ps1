# MCP-MemGate Windows 本地开发环境一键启动脚本（无 Docker，使用 venv）
# 启动三个核心进程：FastMCP 权限网关(8001) + ARQ 异步 Worker + FastAPI 主服务(8000)
$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectRoot

Write-Host "=== MCP-MemGate 本地全栈启动检查 ===" -ForegroundColor Cyan

# 1. 检查虚拟环境
$VenvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
$VenvArq = Join-Path $ProjectRoot ".venv\Scripts\arq.exe"
if (-not (Test-Path $VenvPython)) {
    Write-Host "未检测到 .venv，正在自动创建 Python 虚拟环境并安装依赖..." -ForegroundColor Yellow
    python -m venv .venv
    & $VenvPython -m pip install --upgrade pip
    & $VenvPython -m pip install -r requirements.txt
}

# 2. 检查 .env 配置文件
if (-not (Test-Path (Join-Path $ProjectRoot ".env"))) {
    Copy-Item ".env.example" ".env"
    Write-Host "已从 .env.example 生成 .env，请先填写真实的 MySQL 密码与大模型 API Key！" -ForegroundColor Yellow
}

# 3. 检查本地 MySQL (3306) 与 Redis (6379)
$MysqlTest = Test-NetConnection -ComputerName 127.0.0.1 -Port 3306 -WarningAction SilentlyContinue
if (-not $MysqlTest.TcpTestSucceeded) {
    Write-Host "提示：未检测到本机 3306 端口的 MySQL 8.0 服务，请先启动本地 MySQL。" -ForegroundColor Yellow
} else {
    Write-Host "MySQL (127.0.0.1:3306) 连接正常。" -ForegroundColor Green
}

$RedisTest = Test-NetConnection -ComputerName 127.0.0.1 -Port 6379 -WarningAction SilentlyContinue
if (-not $RedisTest.TcpTestSucceeded) {
    Write-Host "提示：未检测到本机 6379 端口的 Redis 服务，请先双击 G:\Redis\start.bat 启动 Redis。" -ForegroundColor Yellow
} else {
    Write-Host "Redis (127.0.0.1:6379) 连接正常。" -ForegroundColor Green
}

# 4. 独立新窗口拉起 FastMCP 权限网关 (8001) 与 ARQ 异步 Worker
Write-Host "正在独立窗口启动 FastMCP 权限网关 (http://127.0.0.1:8001/mcp)..." -ForegroundColor Cyan
Start-Process powershell -ArgumentList "-NoExit", "-Command", "Set-Location '$ProjectRoot'; & '$VenvPython' -m app.mcp_gateway.server"

Write-Host "正在独立窗口启动 ARQ 异步任务队列 Worker..." -ForegroundColor Cyan
Start-Process powershell -ArgumentList "-NoExit", "-Command", "Set-Location '$ProjectRoot'; & '$VenvArq' app.workers.arq_worker.WorkerSettings"

# 5. 当前窗口启动 FastAPI 主服务与单页控制台 (8000)
Write-Host "正在启动 FastAPI 平台与单页演示控制台 (http://127.0.0.1:8000)..." -ForegroundColor Green
& $VenvPython -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
