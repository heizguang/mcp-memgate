-- ==========================================================
-- MCP-MemGate MySQL 8.0 数据库初始化脚本
-- 包含：6 张网关底座与治理表 + 3 张工业设备运维业务表 + 默认工具策略种子
-- ==========================================================

CREATE DATABASE IF NOT EXISTS mcp_memgate
    DEFAULT CHARACTER SET utf8mb4
    COLLATE utf8mb4_unicode_ci;

USE mcp_memgate;

-- ==========================================
-- 第一部分：网关底座与治理表（6 张）
-- ==========================================

-- 1. 用户与租户角色表
CREATE TABLE IF NOT EXISTS users (
    id              BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    tenant_id       VARCHAR(64)  NOT NULL COMMENT '厂区/租户ID，数据隔离核心维度',
    user_id         VARCHAR(64)  NOT NULL COMMENT '业务用户唯一ID',
    username        VARCHAR(64)  NOT NULL COMMENT '登录用户名',
    role            ENUM('viewer', 'operator', 'admin') NOT NULL DEFAULT 'viewer' COMMENT '巡检员/维修工/车间主管',
    password_hash   VARCHAR(255) NOT NULL COMMENT '密码哈希',
    status          TINYINT      NOT NULL DEFAULT 1 COMMENT '状态：1正常 0禁用',
    created_at      DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    updated_at      DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3),
    UNIQUE KEY uk_tenant_user (tenant_id, user_id),
    UNIQUE KEY uk_tenant_username (tenant_id, username)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='租户用户与角色表';

-- 2. MCP 工具权限策略表
CREATE TABLE IF NOT EXISTS mcp_tool_policies (
    id                  BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    tool_name           VARCHAR(100) NOT NULL UNIQUE COMMENT 'FastMCP注册的工具名',
    description         VARCHAR(255) NOT NULL COMMENT '工具中文说明',
    risk_level          ENUM('L0_READ', 'L1_WRITE', 'L2_HIGH_RISK') NOT NULL COMMENT '风险分级',
    allowed_roles       JSON         NOT NULL COMMENT '允许调用的角色列表，如 ["operator","admin"]',
    rate_limit_per_min  INT          NOT NULL DEFAULT 30 COMMENT '单用户每分钟限流阈值',
    timeout_sec         INT          NOT NULL DEFAULT 15 COMMENT '单次执行超时秒数',
    require_idempotency TINYINT(1)   NOT NULL DEFAULT 0 COMMENT '是否强制幂等键校验',
    enabled             TINYINT(1)   NOT NULL DEFAULT 1 COMMENT '是否启用',
    updated_at          DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='MCP工具风险与权限策略表';

-- 3. 工具执行记录与状态机表（核心：幂等防重 + 断点可查）
CREATE TABLE IF NOT EXISTS tool_executions (
    id              BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    execution_id    VARCHAR(64)  NOT NULL UNIQUE COMMENT '业务执行流水号(UUID)',
    trace_id        VARCHAR(64)  NOT NULL COMMENT '全链路追踪ID',
    tenant_id       VARCHAR(64)  NOT NULL COMMENT '厂区/租户ID',
    user_id         VARCHAR(64)  NOT NULL COMMENT '触发用户ID',
    session_id      VARCHAR(64)  NOT NULL COMMENT '会话ID',
    tool_name       VARCHAR(100) NOT NULL COMMENT '调用工具名',
    idempotency_key VARCHAR(128) NOT NULL COMMENT '幂等键: sha256(session+tool+args+turn)',
    args_json       JSON         NOT NULL COMMENT '脱敏后的入参',
    status          ENUM('PENDING_APPROVAL', 'QUEUED', 'RUNNING', 'SUCCEEDED', 'FAILED', 'REJECTED', 'EXPIRED') NOT NULL COMMENT '执行状态机',
    result_json     JSON         NULL COMMENT '执行结果',
    error_message   TEXT         NULL COMMENT '失败错误信息',
    retry_count     INT          NOT NULL DEFAULT 0 COMMENT '重试次数',
    started_at      DATETIME(3)  NULL COMMENT '开始执行时间',
    finished_at     DATETIME(3)  NULL COMMENT '完成时间',
    created_at      DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    UNIQUE KEY uk_tenant_idem (tenant_id, idempotency_key),
    KEY idx_tenant_user_time (tenant_id, user_id, created_at),
    KEY idx_session_status (session_id, status),
    KEY idx_trace (trace_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='MCP工具执行状态机与幂等表';

-- 4. 高危操作人工审批表（Human-in-the-Loop）
CREATE TABLE IF NOT EXISTS approval_requests (
    id              BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    approval_id     VARCHAR(64)  NOT NULL UNIQUE COMMENT '审批单号',
    execution_id    VARCHAR(64)  NOT NULL UNIQUE COMMENT '关联 tool_executions.execution_id',
    tenant_id       VARCHAR(64)  NOT NULL COMMENT '厂区/租户ID',
    requester_id    VARCHAR(64)  NOT NULL COMMENT '申请人ID',
    approver_id     VARCHAR(64)  NULL COMMENT '审批主管ID',
    tool_name       VARCHAR(100) NOT NULL COMMENT '高危工具名',
    risk_summary    VARCHAR(500) NOT NULL COMMENT '展示给审批人的风险摘要',
    status          ENUM('PENDING', 'APPROVED', 'REJECTED', 'EXPIRED') NOT NULL DEFAULT 'PENDING' COMMENT '审批状态',
    decision_note   VARCHAR(255) NULL COMMENT '审批备注',
    expires_at      DATETIME(3)  NOT NULL COMMENT '审批过期时间，默认10分钟',
    decided_at      DATETIME(3)  NULL COMMENT '审批决策时间',
    created_at      DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    KEY idx_tenant_status_exp (tenant_id, status, expires_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='高危工具人工确认审批表';

-- 5. 长期记忆候选暂存表（防止模型臆测与敏感信息污染向量库）
CREATE TABLE IF NOT EXISTS memory_candidates (
    id              BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    candidate_id    VARCHAR(64)  NOT NULL UNIQUE COMMENT '候选记忆ID',
    tenant_id       VARCHAR(64)  NOT NULL COMMENT '厂区/租户ID',
    user_id         VARCHAR(64)  NOT NULL COMMENT '归属用户ID',
    session_id      VARCHAR(64)  NOT NULL COMMENT '来源会话ID',
    device_code     VARCHAR(64)  NULL COMMENT '关联设备编号，便于按设备过滤',
    category        VARCHAR(32)  NOT NULL COMMENT '记忆分类：fault_exp/preference/workflow/constraint',
    content         TEXT         NOT NULL COMMENT '四要素标准化且脱敏后的候选记忆文本',
    content_hash    CHAR(64)     NOT NULL COMMENT '去重哈希',
    pii_flagged     TINYINT(1)   NOT NULL DEFAULT 0 COMMENT '是否命中敏感信息规则',
    status          ENUM('PENDING', 'CONFIRMED', 'REJECTED', 'BLOCKED_PII') NOT NULL DEFAULT 'PENDING' COMMENT '审核状态',
    mem0_memory_id  VARCHAR(64)  NULL COMMENT '确认写入Mem0后返回的记忆ID',
    created_at      DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    confirmed_at    DATETIME(3)  NULL COMMENT '确认入库时间',
    UNIQUE KEY uk_user_hash (tenant_id, user_id, content_hash),
    KEY idx_tenant_user_status (tenant_id, user_id, status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='长期记忆暂存与审核表';

-- 6. 不可变安全审计日志表（只追加，不修改）
CREATE TABLE IF NOT EXISTS audit_logs (
    id              BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    trace_id        VARCHAR(64)  NOT NULL COMMENT '全链路追踪ID',
    tenant_id       VARCHAR(64)  NOT NULL COMMENT '厂区/租户ID',
    user_id         VARCHAR(64)  NOT NULL COMMENT '操作用户ID',
    action_type     VARCHAR(64)  NOT NULL COMMENT '动作类型：TOOL_CALL/POLICY_DENY/APPROVAL/MEMORY_COMMIT',
    target          VARCHAR(128) NOT NULL COMMENT '目标工具名或记忆ID',
    decision        ENUM('ALLOW', 'DENY', 'REQUIRE_APPROVAL') NOT NULL COMMENT '策略决策结果',
    detail_json     JSON         NULL COMMENT '审计详情（脱敏后）',
    latency_ms      INT          NOT NULL DEFAULT 0 COMMENT '处理耗时（毫秒）',
    created_at      DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    KEY idx_tenant_time (tenant_id, created_at),
    KEY idx_trace (trace_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='安全与行为全链路审计表';

-- ==========================================
-- 第二部分：工业设备运维业务表（3 张）
-- ==========================================

-- 7. 工业设备台账表
CREATE TABLE IF NOT EXISTS devices (
    id              BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    tenant_id       VARCHAR(64)  NOT NULL COMMENT '所属厂区/租户',
    device_code     VARCHAR(64)  NOT NULL COMMENT '设备编号，如 CELL-03 / PUMP-12',
    device_name     VARCHAR(128) NOT NULL COMMENT '设备名称，如 3号铝电解槽',
    device_type     VARCHAR(64)  NOT NULL COMMENT '设备类型: 电解槽/离心泵/高压电机/空压机/传送带',
    workshop        VARCHAR(64)  NOT NULL COMMENT '所属车间',
    status          ENUM('RUNNING', 'WARNING', 'MAINTENANCE', 'STOPPED') NOT NULL DEFAULT 'RUNNING' COMMENT '设备状态',
    installed_at    DATE         NOT NULL COMMENT '投产日期',
    UNIQUE KEY uk_tenant_device (tenant_id, device_code),
    KEY idx_tenant_workshop (tenant_id, workshop)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='工业设备台账表';

-- 8. 设备运行指标与告警记录表
CREATE TABLE IF NOT EXISTS device_metrics (
    id              BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    tenant_id       VARCHAR(64)  NOT NULL COMMENT '所属厂区/租户',
    device_code     VARCHAR(64)  NOT NULL COMMENT '设备编号',
    metric_type     ENUM('TEMPERATURE', 'VIBRATION', 'CURRENT', 'PRESSURE') NOT NULL COMMENT '指标类型',
    metric_value    DECIMAL(10,2) NOT NULL COMMENT '指标数值',
    unit            VARCHAR(16)  NOT NULL COMMENT '指标单位',
    alarm_level     ENUM('NORMAL', 'WARN', 'CRITICAL') NOT NULL DEFAULT 'NORMAL' COMMENT '告警级别',
    alarm_code      VARCHAR(32)  NULL COMMENT '标准故障代码，如 E-CURR-01',
    recorded_at     DATETIME(3)  NOT NULL COMMENT '采集时间',
    KEY idx_tenant_device_time (tenant_id, device_code, recorded_at),
    KEY idx_tenant_alarm (tenant_id, alarm_level, recorded_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='设备运行指标与告警记录表';

-- 9. 工业维修派单表
CREATE TABLE IF NOT EXISTS maintenance_tickets (
    id              BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    ticket_no       VARCHAR(64)  NOT NULL UNIQUE COMMENT '维修工单号',
    tenant_id       VARCHAR(64)  NOT NULL COMMENT '所属厂区/租户',
    device_code     VARCHAR(64)  NOT NULL COMMENT '设备编号',
    creator_id      VARCHAR(64)  NOT NULL COMMENT '创建人ID',
    assignee_id     VARCHAR(64)  NULL COMMENT '指派维修工程师ID',
    fault_summary   VARCHAR(255) NOT NULL COMMENT '故障现象摘要',
    root_cause      VARCHAR(255) NULL COMMENT '初步定位根因',
    priority        ENUM('LOW', 'MEDIUM', 'HIGH', 'URGENT') NOT NULL DEFAULT 'MEDIUM' COMMENT '优先级',
    status          ENUM('OPEN', 'IN_PROGRESS', 'RESOLVED', 'CLOSED') NOT NULL DEFAULT 'OPEN' COMMENT '工单状态',
    execution_id    VARCHAR(64)  NULL COMMENT '关联触发该工单的 tool_executions.execution_id',
    created_at      DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    updated_at      DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3),
    KEY idx_tenant_device_status (tenant_id, device_code, status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='工业维修工单表';

-- ==========================================
-- 第三部分：默认 MCP 工具权限策略种子数据
-- ==========================================

INSERT INTO mcp_tool_policies
    (tool_name, description, risk_level, allowed_roles, rate_limit_per_min, timeout_sec, require_idempotency, enabled)
VALUES
    ('query_device_profile', '查询工业设备基础台账与运行状态', 'L0_READ', JSON_ARRAY('viewer', 'operator', 'admin'), 60, 10, 0, 1),
    ('query_device_metrics', '查询工业设备最近传感器指标与告警记录', 'L0_READ', JSON_ARRAY('viewer', 'operator', 'admin'), 60, 10, 0, 1),
    ('search_fault_manual', '检索标准工业故障代码与维修手册', 'L0_READ', JSON_ARRAY('viewer', 'operator', 'admin'), 60, 10, 0, 1),
    ('create_maintenance_ticket', '异步创建标准化工业设备维修工单（幂等防重）', 'L1_WRITE', JSON_ARRAY('operator', 'admin'), 20, 20, 1, 1),
    ('dispatch_shutdown_notice', '下发设备停机检修通知（高危操作，需主管审批）', 'L2_HIGH_RISK', JSON_ARRAY('operator', 'admin'), 10, 30, 1, 1),
    ('request_spare_parts_purchase', '发起大额工业备件采购申请（高危操作，需主管审批）', 'L2_HIGH_RISK', JSON_ARRAY('operator', 'admin'), 10, 30, 1, 1)
ON DUPLICATE KEY UPDATE
    description = VALUES(description),
    risk_level = VALUES(risk_level),
    allowed_roles = VALUES(allowed_roles),
    rate_limit_per_min = VALUES(rate_limit_per_min),
    timeout_sec = VALUES(timeout_sec),
    require_idempotency = VALUES(require_idempotency),
    enabled = VALUES(enabled);
