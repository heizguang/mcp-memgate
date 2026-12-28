# MCP-MemGate 项目开发约束规范

本文件约束本仓库所有手写及 AI 辅助生成代码，开发过程中必须严格遵守。

## 1. 严格全异步规范

- FastAPI 路由、FastMCP 网关工具与 ARQ Worker 中**严禁使用同步阻塞 I/O**。
- 禁止引入或调用 `requests`、`pymysql`、`time.sleep` 等同步阻塞库或函数。
- 统一使用 `httpx.AsyncClient`、`aiomysql`（配合 SQLAlchemy 2.0 异步引擎）、`redis.asyncio`、`asyncio.sleep`。
- 确需调用同步 SDK（如部分 Mem0 内部调用）时，必须通过 `asyncio.to_thread(...)` 放入线程池执行，禁止阻塞事件循环。

## 2. 安全底线代码化

- 角色权限校验（RBAC）、工具可见性裁剪、`L2_HIGH_RISK` 审批阻断、多租户数据隔离（`tenant_id`）、PII/密钥正则拦截必须通过确定性 Python 代码与数据库约束实现，**严禁依赖 LLM Prompt 约束**。
- 所有业务表及向量库查询必须强制附带 `tenant_id` 条件，禁止跨厂区越权读取或写入。
- 所有写操作工具（`L1_WRITE` / `L2_HIGH_RISK`）必须校验唯一幂等键 `idempotency_key`。

## 3. 全链路可观测性

- 所有 HTTP 请求、SSE 会话、FastMCP 工具调用、ARQ 异步任务必须透传 `trace_id`、`tenant_id` 与 `user_id`。
- 统一使用 `app.infra.logging_conf` 提供的结构化 JSON 日志器，确保日志自带链路字段且中文正常输出。
- 工具放行、拒绝、审批触发、审批决策与记忆确认提交必须追加写入不可变审计表 `audit_logs`。

## 4. 事务与状态机一致性

- 涉及执行状态机流转（例如：审批通过 → 更新 `approval_requests` 与 `tool_executions` 状态 → 投递 ARQ 队列）必须包裹在数据库事务中，避免中间态不一致。
- 同一会话并发请求必须通过 Redis 分布式锁（`SET NX EX` + Lua 原子校验 Token 释放）防止状态竞争。

## 5. 环境部署与仓库管理规范

- **不使用 Docker**：本地 Windows 与目标 Linux 服务器均使用 Python `venv` 管理虚拟环境，直接连接本机 MySQL 8.0、Redis 及 Qdrant（支持 `QDRANT_MODE=local` 嵌入式目录与 `QDRANT_MODE=server` 独立二进制双模式）。
- 路径处理统一使用 `pathlib.Path`，禁止硬编码 Windows 反斜杠路径，确保本地开发完可直接无缝部署至 Linux 服务器。
- **Git 提交与文档规范**：
  - 本地文档 `mcp-memgate-工业设备运维-agent-开发指南.md` 已在 `.gitignore` 中排除，**绝不提交或推送至 GitHub**。
  - 所有代码注释、文档说明、Commit 提交信息与仓库描述统一使用**中文**。
  - 遵循 **Conventional Commits** 提交规范：每次提交聚焦单一职责，标题格式为 `<type>(<scope>): <简明中文标题>`（`type` 取 `feat` / `fix` / `refactor` / `perf` / `test` / `docs` / `chore`），正文简述背景、改动内容与验证结果。
  - 每次功能开发或缺陷修复经静态检查、单测或构建验证通过后，及时提交并推送至远程仓库。
