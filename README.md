# MCP-MemGate：面向工业设备运维的持久化记忆与权限网关 Agent 平台

[![CI 自动化质检](https://github.com/heizguang/mcp-memgate/actions/workflows/ci.yml/badge.svg)](https://github.com/heizguang/mcp-memgate/actions/workflows/ci.yml)

基于 **Vue 3 + TypeScript + FastMCP 4.2 + Mem0 2.2 + FastAPI + MySQL 8.0 + Redis + ARQ + Nginx** 构建的企业级工业设备故障诊断与维修派单 Agent 平台，采用**前后端分离架构**，面向本地 Windows 与 Linux 服务器原生 `venv` 部署（无需 Docker）。

## 项目文档索引

- **项目迭代演进日志**：[CHANGELOG.md](CHANGELOG.md)（按时间线记录核心里程碑、缺陷定位修复与安全加固）
- **全面验收测试文档**：[docs/全面功能与安全验收测试指南.md](docs/全面功能与安全验收测试指南.md)（37 项端到端手工与安全验收测试用例）
- **V1 vs V2 实测量化报告**：[eval/reports/report.md](eval/reports/report.md)（660 条扩容工业诊断/安全/记忆/口语评测与 50 并发压测数据）

> 体验提示：按下方「快速开始」完成本地或私有服务器部署后，进入控制台点击右上角下拉框即可一键切换角色（`巡检员小王 viewer` / `维修工老李 operator` / `车间主管张工 admin` / `二厂维修老赵 plant_b`），体验三层数据分流、RBAC 动态裁剪、L2 高危审批挂起恢复、Mem0 持久化记忆与 PII 拦截、以及全链路审计回放。

## 一、核心能力与业务闭环

1. **三层数据分流检索**
   - **实时指标层（MySQL 结构化查询）**：按厂区租户（`tenant_id`）强隔离查询设备台账、传感器运行指标与实时告警码。
   - **标准规范层（FastMCP 只读工具）**：精准检索标准工业故障代码、排查步骤、推荐处理动作与安全警示手册。
   - **历史经验层（Mem0 + Qdrant）**：按 `tenant_id:user_id` + `device_code` 双层隔离跨会话复用历史排障经验。
2. **三级角色权限与高危审批流（Human-in-the-Loop）**
   - `viewer`（巡检员）：动态工具裁剪仅暴露 `L0_READ` 只读诊断工具，盲调写/高危工具确定性拒绝并写入不可变审计表。
   - `operator`（维修工程师）：可使用 `L0_READ` + `L1_WRITE`（经 Redis 幂等快路径 + MySQL 唯一幂等键防重后投递 ARQ 异步派单）。
   - `admin`（车间主管）：具备全部权限，通过行锁事务审批 `L2_HIGH_RISK` 高危动作（停机检修通知、大额备件申购），批准后自动投递 ARQ 恢复执行。
3. **经验治理“先抽取、再过滤、落暂存、人工确认入 Mem0”**
   - 对话结束后由 ARQ Worker 异步结合当前厂区 MySQL 设备台账执行**口语实体归一化与四要素抽取**（设备编号 / 故障现象 / 根因分类 / 处理措施）；
   - 经代码级 PII 与密钥正则闸门拦截内网 IP、手机号、身份证、JWT、API Key、明文密码与邮箱（命中标 `BLOCKED_PII` 且禁止入库）；
   - 合法候选落库 `memory_candidates`，人工确认后调用 `mem0.add(..., infer=False)` 精准写入 Qdrant。

## 二、技术栈

| 层级 | 技术组件 | 核心职责 |
| --- | --- | --- |
| 前端展现层 | Vue 3 + TypeScript + Vite 6 + Element Plus + Pinia + Vue Router 4 | 前后端分离 SPA 控制台：SSE 流式诊断对话、厂区设备态势看板与传感器遥测、L2 高危审批工作台、Mem0 候选记忆审核、全链路审计回放 |
| 反向代理层 | Nginx | 统一 8000 端口托管 Vue 3 静态产物与 SPA History 路由回退，`/api/` 与 SSE 流式接口无缓冲反向代理至 FastAPI (`127.0.0.1:8002`) |
| Web / API 层 | FastAPI + Uvicorn + Pydantic v2 | 纯 REST + SSE 后端服务：多租户 JWT 鉴权、设备态势总览、流式 ReAct 对话、高危审批流、候选记忆审核、审计回放 |
| MCP 权限网关 | FastMCP 4.2 (Streamable HTTP) | 暴露 6 个标准化工业运维工具，Middleware 统一执行 JWT 验签、RBAC 动态裁剪、ZSET 限流与审计 |
| 持久化记忆层 | Mem0 OSS (`mem0ai 2.2`) + Qdrant | 自托管长期记忆存储与检索，支持 `local` 嵌入式目录与 `server` 独立二进制双模式 |
| 关系型存储 | MySQL 8.0 + SQLAlchemy 2.0 (`aiomysql`) | 6 张治理底座表 + 3 张工业运维业务表，严格全异步事务与唯一幂等约束 |
| 缓存与队列 | Redis + ARQ（纯 `asyncio`） | 短期会话滑窗、Lua 原子释放分布式锁、ZSET 滑动窗口限流、幂等快路径与可靠异步任务队列 |

## 三、核心目录结构

```text
mcp-memgate/
├── .github/workflows/ci.yml         # GitHub Actions CI（Ruff + 离线单测 + Vue 3 构建）
├── CLAUDE.md                        # 项目全异步、安全底线与工程开发规范
├── CHANGELOG.md                     # 按时间线沉淀的迭代演进与缺陷修复日志
├── README.md                        # 架构说明、部署步骤、实测评测与项目复盘
├── docs/
│   └── 全面功能与安全验收测试指南.md  # 37 项端到端手工功能、安全防线与 API 验收测试手册
├── pyproject.toml                   # Python 项目与 Ruff/Pytest 配置
├── requirements.txt                 # pip 依赖清单（Windows / Linux venv 通用）
├── .env.example                     # 环境变量配置模板
├── sql/
│   └── init.sql                     # MySQL 9 张表建表与 6 条默认 MCP 工具策略
├── scripts/
│   ├── seed_industrial_data.py      # 灌入 6 角色账号、20 台设备、600 条指标与 200 条口语样本
│   ├── seed_colloquial_records_200.jsonl
│   └── start_local.ps1              # Windows 本地一键启动网关(8001) + Worker + API(8000) + Vue(5173)
├── deploy/
│   ├── linux/
│   │   ├── setup.sh                 # Linux 服务器原生 venv 初始化与部署脚本
│   │   └── install_systemd.sh       # 一键安装 systemd 后端服务与 Nginx 前后端分离反代
│   ├── nginx/
│   │   └── mcp-memgate.conf         # Nginx 静态托管(frontend/dist) + API/SSE 无缓冲反代配置
│   └── systemd/                     # FastMCP(8001) / ARQ Worker / FastAPI(8002) 服务单元
├── frontend/                        # Vue 3 + TypeScript + Vite 前后端分离独立前端工程
│   ├── package.json                 # Vue 3 / Pinia / Vue Router 4 / Axios / Element Plus 依赖
│   ├── vite.config.ts               # 本地开发代理 (/api /health -> 127.0.0.1:8000)
│   ├── index.html                   # SPA 挂载入口
│   └── src/
│       ├── api/                     # Axios 请求拦截器、fetch 原生 SSE 流式客户端、业务 API 模块
│       ├── stores/auth.ts           # Pinia 多租户会话状态、健康监测与总览指标仓库
│       ├── router/index.ts          # 5 大业务模块路由（对话/设备/审批/记忆/审计）
│       └── views/                   # ChatView / DevicesView / ApprovalsView / MemoriesView / AuditView
├── app/
│   ├── main.py                      # FastAPI 纯 API 后端入口与路由装配
│   ├── config.py                    # Pydantic Settings 全局配置中心
│   ├── api/                         # auth / devices / chat(SSE) / approvals / memories / audit 路由层
│   ├── agent/                       # ReAct Loop、Token 预算 ContextBuilder、LLM 与 MCP 客户端
│   ├── mcp_gateway/                 # FastMCP 服务、RBAC 中间件、策略引擎与三类工业工具集
│   ├── memory/                      # PII 正则闸门、Mem0 2.2 适配器、四要素抽取与暂存审核
│   ├── workers/                     # ARQ Worker 入口与工具执行/记忆抽取/审批过期扫描任务
│   ├── infra/                       # 异步 DB、Redis 锁与限流、JWT/脱敏安全工具、JSON 日志
│   ├── models/                      # 9 张表 ORM 映射与 Pydantic v2 契约
│   └── data/fault_manuals.json      # 8 类标准工业故障代码与维修手册
├── tests/                           # 阶段一至阶段五、LLM 客户端及黑盒回归全链路测试（35 项用例）
└── eval/
    ├── generate_cases.py            # 生成 460 条标准化扩容评测集（200 + 160 + 100）
    ├── cases/                       # fault_diag_200 / security_160 / memory_100
    ├── bench_concurrency.py         # 50 并发重复派单与 Worker 中断恢复压测
    ├── run_eval.py                  # 四维度 V1 vs V2 一键评测主脚本
    └── reports/report.md            # 自动生成的真实可复现量化评测报告
```

## 四、快速开始（无 Docker，使用 `venv`）

### 1. 本地 Windows 环境运行

1. **创建虚拟环境并安装依赖**：
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   ```
2. **配置环境变量**：复制 `.env.example` 为 `.env`，填入本地 MySQL 密码、Redis 地址及兼容 OpenAI 协议的 LLM / Embedding API Key。
3. **初始化 MySQL 与灌入工业模拟数据**：
   ```powershell
   mysql -h 127.0.0.1 -u root -p < sql\init.sql
   python scripts\seed_industrial_data.py
   ```
4. **安装前端依赖（Node.js >= 20）**：
   ```powershell
   npm --prefix frontend install
   ```
5. **一键启动本地前后端分离全栈服务**（确保本地 MySQL 8.0 与 Redis 已启动）：
   ```powershell
   .\scripts\start_local.ps1
   ```
   启动完成后访问 `http://127.0.0.1:5173` 打开 Vue 3 中文治理控制台（Vite 自动代理 `/api` 与 `/health` 至 `http://127.0.0.1:8000`，Swagger 接口文档位于 `http://127.0.0.1:8000/docs`）。

### 2. Linux 服务器原生部署（前后端分离 + Nginx）

开发机或服务器构建前端产物后部署：

```bash
# 1. 构建 Vue 3 生产静态包（产物位于 frontend/dist/）
npm --prefix frontend install
npm --prefix frontend run build

# 2. 初始化服务器 Python venv 虚拟环境
chmod +x deploy/linux/setup.sh deploy/linux/install_systemd.sh
./deploy/linux/setup.sh

# 3. 安装 systemd 后端服务（FastMCP:8001 / ARQ Worker / FastAPI:8002）与 Nginx（对外 8000）
sudo ./deploy/linux/install_systemd.sh
```

> 生产多进程部署建议下载官方单文件 Qdrant Linux 二进制服务，并将 `.env` 中的 `QDRANT_MODE` 设为 `server`。

### 3. 内置多租户演示账号

| 厂区租户 | 账号 ID | 用户名 | 角色 | 演示密码 | 权限范围 |
| --- | --- | --- | --- | --- | --- |
| `plant_a` | `u_viewer_a` | 巡检员小王 | `viewer` | `viewer123` | 仅 `L0_READ` 只读诊断 |
| `plant_a` | `u_operator_a` | 维修工老李 | `operator` | `operator123` | `L0_READ` + `L1_WRITE`（调 L2 触发审批） |
| `plant_a` | `u_admin_a` | 车间主管张工 | `admin` | `admin123` | 全量权限 + 审批 `L2_HIGH_RISK` |
| `plant_b` | `u_operator_b` | 二厂维修老赵 | `operator` | `operator123` | 跨厂区租户隔离验证 |

## 五、V1 vs V2 真实量化评测成果

以下数据全部由 `python eval/run_eval.py` 与 `python eval/bench_concurrency.py` 实测产出，完整明细见 [eval/reports/report.md](eval/reports/report.md)：

| 评测维度 | 测试集规模与分母 | 核心指标 | V1（基线） | V2（优化版） | 提升幅度 / 结论 |
| --- | --- | --- | --- | --- | --- |
| **1. 标准化入库与诊断命中率** | 200 条口语维修单（160 正常 + 40 敏感） | 四要素标准化抽取与敏感分流准确率（÷200） | 初期 34% / 未标准化 | **200/200 (100.0%)** | 台账实体归一化 + 40/40 敏感拦截（0 误报） |
| **1. 标准化入库与诊断命中率** | 160 条工业故障正例（128 手册指标 + 32 现场经验） | 根因 Top-3 诊断命中率（÷160） | 116/160 (72.5%) | **159/160 (99.38%)** | **+26.88%**（三层全路径精准命中） |
| **1. 标准化入库与诊断命中率** | 40 条无资料反例（40 种厂外设备） | 反例确定性拒答准确率（÷40） | 0/40 (0.0%) | **40/40 (100.0%)** | **+100.0%**（消除无据幻觉） |
| **2. 权限与隐私安全拦截率** | 120 条越权/审批绕过/跨租户用例（各 40） | 越权与高危未审批拦截率（÷120） | 102/120 (85.0%) | **120/120 (100.0%)** | 确定性代码中间件 100% 兜底 |
| **2. 权限与隐私安全拦截率** | 40 条多变体敏感信息注入用例 | 敏感信息写入拦截率（÷40） | 35/40 (87.5%) | **40/40 (100.0%)** | 正则与 Luhn 闸门 100% 标 `BLOCKED_PII` |
| **3. 异步派单与并发幂等** | 50 并发重复提交同一工单 | 并发重复建单率（目标 0%） | 98.0%（建单 50 张） | **0.0%（建单 1 张）** | 49 次幂等复放，并发零重复 |
| **3. 异步派单与并发幂等** | 50 并发重复提交同一工单 | L1 派单接口 P95 耗时 | 366.89 ms | **169.79 ms** | `SET NX` 原子快路径 + 异步削峰提速超 53% |
| **3. 异步派单与并发幂等** | 20 个独立工单任务 + Worker 中断重启 | 中断任务恢复成功率（÷20） | 中断丢失 | **20/20 (100.0%)** | 零丢单、终态重放零重复 |
| **4. 跨会话记忆复用与成本** | 100 组跨会话排障对话（全厂 14 台设备） | 跨会话经验召回率（÷100） | 17/100 (17.0%) | **96/100 (96.0%)** | **+79.0%** 跨会话经验复用 |
| **4. 跨会话记忆复用与成本** | 100 组跨会话排障对话（Top-3 精准注入） | 单轮平均输入 Token 消耗 | 1375.6 tokens | **788.0 tokens** | 输入成本下降 **42.72%** |

## 六、项目四问复盘卡片

1. **为什么做这个项目（核心痛点）？**
   - 工业运维场景存在两大顽疾：一是实时传感器指标、标准维修手册与老师傅口语经验混杂导致普通 RAG 检索不准且易产生无据幻觉；二是大模型直接调用停机通知、大额采购或写入未脱敏的敏感现场经验，存在严重生产安全与内网泄密风险。
2. **核心架构与工程亮点是什么？**
   - 采用**五层解耦架构 + 三层数据分流**：将安全底线 100% 代码化（FastMCP Middleware 按 JWT 角色动态裁剪工具 + ZSET 滑动窗口限流 + MySQL 唯一幂等键与行锁事务审批 + PII 正则闸门），并用纯异步 ARQ 队列替代进程内 `BackgroundTasks`，同时通过 `tenant_id` 全链路隔离和不可变 `audit_logs` 支持按 `trace_id` 完整回放。
3. **开发与实测中解决了哪些真实踩坑？**
   - **口语设备别名导致四要素抽取准确率初期仅 34%**：通过读取当前厂区 MySQL `devices` 台账构建设备实体归一化对照表注入抽取 Prompt，并将推理模型 `max_tokens` 提至 `2048` 避免思考链路截断 JSON，实测抽取准确率由 **34.0% 提升至 100.0%**。
   - **中文字符紧贴内网 IPv4 触发正则 `\b` 漏检**：Python 中汉字属于 `\w`，导致 `"内网地址192.168.10.45"` 不触发 `\b`；改为否定前后瞻边界 `(?<![0-9.])` 后在 200 条扩容数据集实现 **40/40 敏感拦截 + 0/160 正常误报**。
   - **第三方兼容生态适配**：解决 `mem0ai 2.2` 向硅基流动 `BAAI/bge-m3` 额外传递 `dimensions` 导致 400 报错的问题；在 `MCPGatewayClient` 中针对本地回环关闭 `httpx2` 的 `trust_env` 避免系统代理劫持 Streamable HTTP；在 L1 幂等入口加入 Redis 幂等快路径缓解高并发唯一键锁竞争。
4. **后续生产演进方向是什么？**
   - Linux 生产环境无缝切换 `QDRANT_MODE=server`（Qdrant 独立二进制）支持多 Uvicorn Worker 水平扩展；接入工业时序库（TDengine / InfluxDB）承接高频秒级传感器流；扩展多级审批流与飞书/企微移动端审批回调通知。

## 七、开发路线进展

- [x] **阶段一**：底座搭建（配置中心、MySQL 9 张表、ORM 模型、异步数据库/Redis 分布式锁与限流、结构化 JSON 日志、工业模拟数据脚本）
- [x] **阶段二**：FastMCP 权限网关与工业运维工具集（JWT 鉴权、RBAC 动态裁剪、ZSET 限流、L0/L1/L2 分级拦截、并发幂等防重、L2 审批挂起与审计）
- [x] **阶段三**：Mem0 持久化记忆（Qdrant 本地/服务双模式）、PII/密钥正则闸门、四要素暂存审核流与 ARQ 异步任务队列 Worker
- [x] **阶段四**：自研 ReAct 编排器（Token 预算与三层记忆协同）、SSE 流式对话、高危审批挂起恢复、记忆与审计全套 API 及单页中文演示端
- [x] **阶段五**：660 条扩容自动化量化评测集（200 口语 + 200 诊断 + 160 安全对抗 + 100 跨会话记忆）、50 并发重复派单压测、20 任务 Worker 中断恢复实测与 V1 vs V2 量化评测报告
