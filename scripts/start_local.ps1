# MCP-MemGate Windows 本地前后端分离开发环境一键启动脚本（无 Docker，使用 venv + Node/Vite）
# 启动四个核心进程：FastMCP 权限网关(8001) + ARQ 异步 Worker + FastAPI 纯 API 后端(8000) + Vue 3 Vite 前端(5173)
$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectRoot

Write-Host "=== MCP-MemGate 本地前后端分离全栈启动检查 ===" -ForegroundColor Cyan

# 1. 检查 Python 虚拟环境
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

# 3. 检查前端依赖 (Vue 3 + Vite)
$FrontendDir = Join-Path $ProjectRoot "frontend"
$NodeModulesDir = Join-Path $FrontendDir "node_modules"
$NpmCmd = Get-Command npm -ErrorAction SilentlyContinue
if ($NpmCmd -and (-not (Test-Path $NodeModulesDir))) {
    Write-Host "未检测到 frontend\node_modules，正在自动安装 Vue 3 前端依赖..." -ForegroundColor Yellow
    npm --prefix $FrontendDir install
}

# 4. 检查本地 MySQL (3306) 与 Redis (6379)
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

# 5. 独立新窗口拉起 FastMCP 权限网关 (8001)、ARQ 异步 Worker 与 Vue 3 前端开发服务器 (5173)
Write-Host "正在独立窗口启动 FastMCP 权限网关 (http://127.0.0.1:8001/mcp)..." -ForegroundColor Cyan
Start-Process powershell -ArgumentList "-NoExit", "-Command", "Set-Location '$ProjectRoot'; & '$VenvPython' -m app.mcp_gateway.server"

Write-Host "正在独立窗口启动 ARQ 异步任务队列 Worker..." -ForegroundColor Cyan
Start-Process powershell -ArgumentList "-NoExit", "-Command", "Set-Location '$ProjectRoot'; & '$VenvArq' app.workers.arq_worker.WorkerSettings"

if ($NpmCmd) {
    Write-Host "正在独立窗口启动 Vue 3 + Vite 前端开发控制台 (http://127.0.0.1:5173)..." -ForegroundColor Green
    Start-Process powershell -ArgumentList "-NoExit", "-Command", "Set-Location '$FrontendDir'; npm run dev"
} else {
    Write-Host "未检测到 npm，跳过 Vue 前端 dev server，请安装 Node.js >= 20 后在 frontend 目录执行 npm install && npm run dev。" -ForegroundColor Yellow
}

# 6. 当前窗口启动 FastAPI 纯 API 后端服务 (8000)
Write-Host "正在启动 FastAPI 纯 API 后端服务 (http://127.0.0.1:8000，Swagger 文档 /docs)..." -ForegroundColor Green
& $VenvPython -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
