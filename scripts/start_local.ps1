# MCP-MemGate Windows 本地开发环境辅助启动脚本（无需 Docker）
$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectRoot

Write-Host "=== MCP-MemGate 本地环境启动检查 ===" -ForegroundColor Cyan

# 1. 检查虚拟环境
$VenvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $VenvPython)) {
    Write-Host "未检测到 .venv，正在自动创建 Python 虚拟环境..." -ForegroundColor Yellow
    python -m venv .venv
    & $VenvPython -m pip install --upgrade pip
    & $VenvPython -m pip install -r requirements.txt
}

# 2. 检查 .env 配置文件
if (-not (Test-Path (Join-Path $ProjectRoot ".env"))) {
    Copy-Item ".env.example" ".env"
    Write-Host "已从 .env.example 生成 .env，请先填写真实的 MySQL 密码与大模型 API Key！" -ForegroundColor Yellow
}

# 3. 检查本地 Redis (127.0.0.1:6379)
$RedisTest = Test-NetConnection -ComputerName 127.0.0.1 -Port 6379 -WarningAction SilentlyContinue
if (-not $RedisTest.TcpTestSucceeded) {
    Write-Host "提示：未检测到本机 6379 端口的 Redis 服务，请先双击 G:\Redis\start.bat 启动 Redis。" -ForegroundColor Yellow
} else {
    Write-Host "Redis (127.0.0.1:6379) 连接正常。" -ForegroundColor Green
}

# 4. 启动 FastAPI 应用
Write-Host "正在启动 FastAPI 服务 (http://127.0.0.1:8000)..." -ForegroundColor Cyan
& $VenvPython -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
