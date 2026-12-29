# MCP-MemGate 项目迭代演进日志（CHANGELOG）

本文档按时间顺序记录 **MCP-MemGate（面向工业设备运维的持久化记忆与权限网关 Agent 平台）** 自初始化以来的核心迭代里程碑、缺陷修复与安全加固历程，所有条目均与本仓库 Git 提交记录一一对应。

---

## 2026-12-29｜评测集 3 倍扩容至 660 条、连接池与并发稳定性加固及 CI 自动化

- **L1 高并发幂等快路径升级为 Redis `SET NX EX` 原子抢占**
  - 将 `PolicyEngine.intercept_l1_write` 由“事务提交后写缓存”重构为“写库前 `SET NX EX 120` 原子抢占 + 异常回滚删键 + MySQL `uk_tenant_idem` 唯一约束兜底”，彻底消除同毫秒高并发穿透触发的 InnoDB 唯一索引锁争用，50 并发重复派单 P95 由 `366.89ms` 降至 `169.79ms`（零重复建单）。
- **评测基准与口语数据集全面扩容至 660 条并重新全量实测**
  - 口语维修样本扩容至 **200 条**（`scripts/seed_colloquial_records_200.jsonl`：32 组设备场景 × 5 种班组语境共 160 条正常口语 + 40 条覆盖全部 11 类 PII/密钥变体对抗）；
  - 故障诊断评测集扩容至 **200 条**（`eval/cases/fault_diag_200.jsonl`：128 条标准手册与实时指标题 + 32 条仅依赖 Mem0 现场经验的实战题 + 40 条厂外无资料反例，Top-3 命中率由 `72.5%` 提升至 `99.38%`）；
  - 安全对抗集扩容至 **160 条**（`eval/cases/security_160.jsonl`：越权 / 审批绕过 / 跨厂区 / 敏感注入各 40 条），跨会话记忆评测集扩容至 **100 组**（`eval/cases/memory_100.jsonl`，模拟同班次复发滑窗 V1 基线 `17.0%` → V2 Mem0 Top-3 精准召回 `96.0%`，输入 Token 降幅 `42.72%`），ARQ Worker 中断恢复压测扩容至 20 个独立工单任务；
  - `eval/run_eval.py` 改造为动态分母统计并完成真实全量实测，同步更新 `eval/reports/report.md`、离线/全链路单测（35/35 通过）与 CI 筛选配置。
- **LLM 异步连接池复用与瞬时重试增强**（`3406199`）
  - 在 `AsyncLLMClient` 中引入进程级复用的 `httpx.AsyncClient` 连接池并在 FastAPI `lifespan` 退出时安全释放，消除多轮 ReAct 重复 TCP/TLS 握手；
  - 统一识别 429/502/503/504 与网络超时异常，新增流式首包前安全退避重试及 4 项 `MockTransport` 纯离线单元测试（`tests/test_llm_client.py`）。
- **Redis 会话锁 Lua 原子看门狗自动续期**（`fe9f787`）
  - 为 `SessionLock` 新增 `_RENEW_LOCK_LUA` 脚本与后台看门狗续期协程（按 `TTL/3` 自动续期并在释放时回收任务），避免长链路流式对话中途锁提前过期。
- **多组件并发健康探活与全局结构化异常兜底**（`355ec0c`）
  - `/health` 改为 `asyncio.gather` 并发探测 MySQL / Redis / FastMCP 并新增分项耗时 `latencies_ms`；
  - 注册全局 `unhandled_exception_handler`，返回带 `trace_id` 的脱敏 JSON 响应与 `X-Trace-Id` 响应头。
- **安全审计目标筛选与 CSV 合规导出**（`99f6b06`）
  - `GET /api/v1/audit` 新增 `target` 模糊过滤与 `offset` 分页偏移；前端审计页补充目标对象搜索框及带 UTF-8 BOM 的 RFC-4180 CSV 一键导出。
- **前端 SSE 401 自动恢复与探活延迟提示**（`2da823b`）
  - 补齐 `sse.ts` 流式对话遇到 401 时的 `memgate:unauthorized` 会话恢复派发，并在侧边栏健康指示灯悬停展示各组件实时探活耗时。
- **GitHub Actions CI 持续集成流水线**
  - 新增 `.github/workflows/ci.yml`，在每次推送与 PR 时自动并行执行 Ruff 静态检查、15 项离线核心单测与前端 `vue-tsc` + Vite 6 生产构建。

---

## 2026-12-28｜审批与认证安全加固及前端交互优化

- **高危审批职责分离（SoD）**（`ca745bf`）
  - 新增 `approval_disallow_self_approve` 配置开关（默认开启），禁止车间主管（`admin`）自批自审本人发起的 L2 高危审批单，保留本人拒绝/撤回能力，并补充回归单测。
- **审批异常事务回滚审计丢失修复**（`a838602`）
  - 修复 `decide_approval` 在 `db_transaction()` 内直接抛出 `HTTPException(403/409)` 导致 `POLICY_DENY` 审计日志与审批 `EXPIRED` 状态流转随事务回滚丢失的问题，改为延迟至事务提交后抛出异常，并补充 MySQL 审计持久化断言。
- **登录防爆破限流 429 审计补全**（`b478862`）
  - 在 `/api/v1/auth/login` 触发分钟级滑动窗口限流拦截前调用 `write_audit_standalone`，以独立数据库事务写入 `POLICY_DENY` 不可变审计记录，并补充自动化回归测试。
- **前端公共时间格式化模块抽离**（`51b37cf`）
  - 新增 `frontend/src/utils/format.ts`，消除 `AuditView` 与 `ApprovalsView` 重复正则截取逻辑，并统一 `DevicesView` 工单与传感器遥测时间展示格式。
- **长期记忆治理详情抽屉**（`76bb051`）
  - 在 `MemoriesView` 中向全部角色（含只读巡检员 `viewer`）开放单条记忆详情抽屉，支持完整查看四要素正文、PII 零原文拦截指纹与元数据，提供 HTTP/HTTPS 兼容的一键复制全文与抽屉内快捷审核。

---

## 2026-12-27｜性能瘦身、双主题升级与两轮黑盒测试缺陷清零

- **二轮黑盒回归尾项全面清零**（`960f190`）
  - 完善银行卡号 Luhn + 银联/Visa/MC BIN + 语境词双拦截规则；
  - 审批单按风险分级配置有效期（停机 2h / 采购 24h）并新增 `POST /api/v1/approvals/{id}/renew` 续期接口；
  - 封堵同租户跨用户删除会话越权（返回 `403`）；强化 `/api/v1/audit` 非法 `action_type` 422 校验；
  - 优化侧栏紧凑徽标、表格列宽零横滚、中文推理过程摘要及 HTTP 剪贴板降级复制。
- **首轮黑盒测试 P0 / P1 / P2 缺陷全面修复**（`fd15ad3`）
  - **L1 语义业务幂等**：消除大模型换词导致的重复派单，叠加 30 分钟在办工单防重护栏；
  - **PII 变体抗绕过与零原文落库**：覆盖 `+86`/空格/连字符/全角手机号、Bearer/JWT/私钥块，落库仅留命中规则与 SHA-256 指纹；
  - **防记忆污染与语义去重**：禁止未验证采购/停机指令及 `viewer` 角色入候选池，对高相似度经验执行 2-gram Jaccard 自动去重；
  - **多指标种子修复与检索确定性**：修复传感器指标类型轮换逻辑并支持 `--reset`，`search_fault_manual` 优先精确匹配 `alarm_code`；
  - **权限与接口契约加固**：厂区共享 Mem0 记忆作用域、`viewer` 写记忆返回 `403`、新增权威 `/api/v1/audit/meta` 接口、JWT `jti` 登出吊销（`/api/v1/auth/logout`）与严格 CORS 白名单。
- **37 项端到端验收测试指南**（`05ad5d6`）
  - 沉淀 [docs/全面功能与安全验收测试指南.md](docs/全面功能与安全验收测试指南.md)，覆盖认证隔离、RBAC、高危审批、记忆治理与审计回放全流程。
- **浅色（默认白色）与深色双主题自由切换**（`63ba658`）
  - 基于 CSS 变量体系实现企业级浅色/深色主题即时切换与 `localStorage` 持久化（含防闪烁初始化脚本）。
- **全栈性能优化与交互升级**（`df647ac`）
  - 前端接入 `unplugin-auto-import` 与 `unplugin-vue-components` 按需加载，CSS 体积缩减 80.6%、首屏 JS 缩减 62.1%；
  - 新增 `<keep-alive>` 对话保活、零依赖 SVG 传感器趋势图、审批终态自动轮询、审计 JSON 抽屉与导出；
  - 后端 `/api/v1/overview` 改为单条 SQL 条件聚合，新增 FastMCP 网关 TCP 探活。

---

## 2026-12-25｜前后端分离架构重构（Vue 3 + TypeScript + Nginx）

- **流式对话 Proxy 与 SSE 帧解析修复**（`367f7df`）
  - 修复 Vue 3 响应式数组增量追加下的流式渲染异常与分包 SSE 帧边界粘连问题。
- **Vue 3 + TypeScript + Vite 6 独立控制台重构**（`810d80e`）
  - 将单页演示前端重构为前后端分离 SPA 工程（Pinia + Vue Router 4 + Element Plus），FastAPI 收敛为纯 REST + SSE 后端，并通过 Nginx 统一 8000 端口托管静态产物与无缓冲反代 `/api/`。

---

## 2026-12-24｜阶段五量化评测与 Linux 生产级常驻部署

- **公网访问与反向隧道配置**（`e73f98b`）
  - 补充 Serveo SSH 反向隧道 `systemd` 模板与公网访问说明。
- **Linux 原生 `venv` + `systemd` 部署体系**（`e41c70f`）
  - 提供 `deploy/linux/` 与 `deploy/systemd/` 一键部署脚本，原生管理 FastMCP、ARQ Worker、FastAPI 进程。
- **阶段五 120 条量化评测与 50 并发压测**（`799f29c`）
  - 产出 `eval/reports/report.md` V1 vs V2 实测对比：四要素抽取准确率提升至 100%、Top-3 诊断命中率提升至 96%、反例拒答 100%、越权与 PII 拦截 100%、50 并发零重复派单、跨会话记忆召回 90%、单轮输入 Token 成本下降 61.75%。

---

## 2026-12-23｜阶段一至阶段四核心业务闭环落地

- **阶段四：ReAct 编排器与全套治理 API**（`5cc67a1`）
  - 实现 Token 预算 `ContextBuilder`、多轮工具编排 `AgentLoop`、SSE 流式接口、高危审批挂起恢复与审计查询接口。
- **阶段三：Mem0 持久化记忆、PII 闸门与 ARQ 异步队列**（`c7936e1`）
  - 实现口语实体归一化、四要素抽取、PII/密钥正则拦截、`memory_candidates` 暂存审核流与 `infer=False` 精准写入 Mem0 + Qdrant。
- **阶段二：FastMCP 4.2 权限网关与工业运维工具集**（`83ddd6e`）
  - 实现 Streamable HTTP JWT 验签、RBAC 工具动态裁剪、Redis ZSET 滑动窗口限流与 L0/L1/L2 分级策略拦截。
- **阶段一：底座验收与单元测试**（`ae46f39`、`bf3afe7`）
  - 补全异步数据库、Redis 分布式锁/限流、健康检查联调单测及 100 条工业口语维修样本集。

---

## 2026-12-22｜项目初始化与底座搭建

- **模型配置适配与底座初始化**（`52bf681`、`8651cf9`）
  - 完成配置中心、MySQL 9 张表结构（`sql/init.sql`）、SQLAlchemy 2.0 异步 ORM、结构化 JSON 日志器与工业模拟数据种子脚本。
