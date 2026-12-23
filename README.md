# MCP-MemGate：面向工业设备运维的持久化记忆与权限网关 Agent 平台

基于 **FastMCP + Mem0 + FastAPI + MySQL 8.0 + Redis + ARQ** 构建的企业级工业设备故障诊断与维修派单 Agent 平台，面向本地与 Linux 原生 `venv` 环境部署（无需 Docker）。

## 核心能力与业务闭环

1. **三层数据分流检索**
   - **实时指标层（MySQL 结构化查询）**：按厂区租户隔离查询设备台账、运行指标与实时告警。
   - **标准规范层（FastMCP 只读工具）**：检索标准故障代码、排查步骤与维修手册。
   - **历史经验层（Mem0 + Qdrant）**：按 `tenant_id` / `user_id` / `device_code` 跨会话复用历史排障经验。
2. **三级角色权限与高危审批流（Human-in-the-Loop）**
   - `viewer`（巡检员）：仅可见并调用 `L0_READ` 只读诊断工具。
   - `operator`（维修工程师）：可使用 `L0_READ` + `L1_WRITE`（经幂等键防重校验后进入 ARQ 异步派单）。
   - `admin`（车间主管）：具备全部权限，负责审批 `L2_HIGH_RISK` 高危动作（停机检修通知、大额备件申购）。
3. **经验治理“先暂存、后确认”入库**
   - 对话结束后由 ARQ Worker 异步将口语化维修反馈抽取为「设备编号 / 故障现象 / 根因分类 / 处理措施」四要素；
   - 经 PII 与密钥正则过滤器拦截敏感信息（命中标记 `BLOCKED_PII`）；
   - 合法候选落库 `memory_candidates`，经人工确认后以 `infer=False` 精准写入 Mem0。

## 技术栈

| 层级 | 技术组件 | 核心职责 |
| --- | --- | --- |
| Web / API 层 | FastAPI + Uvicorn + Pydantic v2 | SSE 流式对话、高危审批回调、候选记忆审核、全链路审计查询 |
| MCP 权限网关 | FastMCP 3.x (Streamable HTTP) | 标准化暴露工业运维工具，Middleware 统一执行 RBAC 裁剪、限流与审计 |
| 持久化记忆层 | Mem0 OSS (`mem0ai`) + Qdrant | 自托管记忆检索与写入，支持 `local` 嵌入式与 `server` 独立二进制双模式 |
| 关系型存储 | MySQL 8.0 + SQLAlchemy 2.0 (`aiomysql`) | 治理底座 6 张表 + 工业运维业务 3 张表 |
| 缓存与队列 | Redis + ARQ（纯 `asyncio`） | 短期会话滑窗、Lua 分布式锁、ZSET 滑动窗口限流、可靠异步任务队列 |

## 目录结构

```text
mcp-memgate/
├── CLAUDE.md                        # 项目开发与安全约束规范
├── README.md                        # 项目说明与部署文档
├── pyproject.toml                   # Python 项目与依赖定义
├── requirements.txt                 # pip 依赖清单
├── .env.example                     # 环境变量配置模板
├── sql/
│   └── init.sql                     # MySQL 9 张表建表与默认策略初始化脚本
├── scripts/
│   ├── seed_industrial_data.py      # 工业设备/500条告警指标/100条口语记录/手册数据灌库脚本
│   └── start_local.ps1              # Windows 本地开发环境启动脚本
├── deploy/
│   └── linux/
│       └── setup.sh                 # Linux 服务器 venv 初始化部署脚本
└── app/
    ├── config.py                    # Pydantic Settings 配置中心
    ├── infra/                       # 基础设施层（异步 DB、Redis 锁与限流、结构化 JSON 日志）
    ├── models/                      # ORM 数据模型（9 张表）与 Pydantic Schema
    ├── data/                        # 标准工业故障手册等静态知识数据
    ├── api/                         # FastAPI 路由层（后续阶段完善）
    ├── agent/                       # ReAct 编排核心（后续阶段完善）
    ├── mcp_gateway/                 # FastMCP 权限网关与工业运维工具（后续阶段完善）
    ├── memory/                      # Mem0 适配器、PII 过滤与暂存审核（后续阶段完善）
    └── workers/                     # ARQ 异步任务队列 Worker（后续阶段完善）
```

## 快速开始（无 Docker，使用 `venv`）

### 1. 本地 Windows 环境准备

1. **创建并激活虚拟环境**：
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   ```
2. **准备配置文件**：
   ```powershell
   Copy-Item .env.example .env
   # 编辑 .env，填入 MySQL、Redis 与 LLM/Embedding API Key
   ```
3. **初始化 MySQL 数据库**：
   ```powershell
   mysql -u root -p < sql\init.sql
   ```
4. **启动本地 Redis**（默认监听 `127.0.0.1:6379`，已开启 AOF 持久化），并运行种子数据灌库脚本：
   ```powershell
   python scripts\seed_industrial_data.py
   ```

### 2. Linux 服务器原生部署

上传代码后（已通过 `.gitignore` 排除 `.venv/` 与 `.env`）：

```bash
chmod +x deploy/linux/setup.sh
./deploy/linux/setup.sh
```

> 生产环境建议将 `.env` 中的 `QDRANT_MODE` 设为 `server`，并搭配官方单文件 Qdrant Linux 二进制运行以支持多进程并发访问。

## 开发路线进展

- [x] **阶段一**：底座搭建（配置中心、MySQL 9 张表、ORM 模型、异步数据库/Redis 分布式锁与限流、结构化 JSON 日志、工业模拟数据脚本）
- [x] **阶段二**：FastMCP 权限网关与工业运维工具集（JWT 鉴权、RBAC 动态裁剪、ZSET 限流、L0/L1/L2 分级拦截、并发幂等防重、L2 审批挂起与审计）
- [x] **阶段三**：Mem0 持久化记忆（Qdrant 本地/服务双模式）、PII/密钥正则闸门、四要素暂存审核流与 ARQ 异步任务队列 Worker
- [x] **阶段四**：自研 ReAct 编排器（Token 预算与三层记忆协同）、SSE 流式对话、高危审批挂起恢复、记忆与审计全套 API 及单页中文演示端
- [ ] **阶段五**：自动化量化评测（V1 vs V2）与 50 并发幂等压测报告
