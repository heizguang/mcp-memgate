"""MySQL 8.0 全部 9 张业务与治理表的 SQLAlchemy 2.0 ORM 映射模型。"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Date,
    Enum,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.mysql import DATETIME
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    """ORM 模型统一基类。"""


# ==========================================
# 第一部分：网关底座与治理表（6 张）
# ==========================================


class User(Base):
    """1. 租户用户与角色表。"""

    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("tenant_id", "user_id", name="uk_tenant_user"),
        UniqueConstraint("tenant_id", "username", name="uk_tenant_username"),
        {"comment": "租户用户与角色表"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="厂区/租户ID")
    user_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="业务用户唯一ID")
    username: Mapped[str] = mapped_column(String(64), nullable=False, comment="登录用户名")
    role: Mapped[str] = mapped_column(
        Enum("viewer", "operator", "admin", name="user_role_enum"),
        nullable=False,
        default="viewer",
        comment="巡检员/维修工/车间主管",
    )
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False, comment="密码哈希")
    status: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1, comment="1正常 0禁用")
    created_at: Mapped[datetime] = mapped_column(
        DATETIME(fsp=3), nullable=False, server_default=func.current_timestamp(3)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DATETIME(fsp=3),
        nullable=False,
        server_default=func.current_timestamp(3),
        onupdate=func.current_timestamp(3),
    )


class McpToolPolicy(Base):
    """2. MCP 工具风险与权限策略表。"""

    __tablename__ = "mcp_tool_policies"
    __table_args__ = ({"comment": "MCP工具风险与权限策略表"},)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    tool_name: Mapped[str] = mapped_column(String(100), nullable=False, unique=True, comment="工具名")
    description: Mapped[str] = mapped_column(String(255), nullable=False, comment="工具中文说明")
    risk_level: Mapped[str] = mapped_column(
        Enum("L0_READ", "L1_WRITE", "L2_HIGH_RISK", name="tool_risk_level_enum"),
        nullable=False,
        comment="风险分级",
    )
    allowed_roles: Mapped[list[str]] = mapped_column(JSON, nullable=False, comment="允许的角色列表")
    rate_limit_per_min: Mapped[int] = mapped_column(Integer, nullable=False, default=30, comment="每分钟限流")
    timeout_sec: Mapped[int] = mapped_column(Integer, nullable=False, default=15, comment="超时秒数")
    require_idempotency: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0, comment="是否强制幂等")
    enabled: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1, comment="是否启用")
    updated_at: Mapped[datetime] = mapped_column(
        DATETIME(fsp=3),
        nullable=False,
        server_default=func.current_timestamp(3),
        onupdate=func.current_timestamp(3),
    )


class ToolExecution(Base):
    """3. MCP 工具执行状态机与幂等表。"""

    __tablename__ = "tool_executions"
    __table_args__ = (
        UniqueConstraint("tenant_id", "idempotency_key", name="uk_tenant_idem"),
        Index("idx_tenant_user_time", "tenant_id", "user_id", "created_at"),
        Index("idx_session_status", "session_id", "status"),
        Index("idx_trace", "trace_id"),
        {"comment": "MCP工具执行状态机与幂等表"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    execution_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, comment="执行流水号")
    trace_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="全链路追踪ID")
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="厂区/租户ID")
    user_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="触发用户ID")
    session_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="会话ID")
    tool_name: Mapped[str] = mapped_column(String(100), nullable=False, comment="调用工具名")
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False, comment="唯一幂等键")
    args_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, comment="脱敏后的入参")
    status: Mapped[str] = mapped_column(
        Enum(
            "PENDING_APPROVAL",
            "QUEUED",
            "RUNNING",
            "SUCCEEDED",
            "FAILED",
            "REJECTED",
            "EXPIRED",
            name="tool_exec_status_enum",
        ),
        nullable=False,
        comment="执行状态",
    )
    result_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True, comment="执行结果")
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True, comment="错误信息")
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, comment="重试次数")
    started_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=3), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=3), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DATETIME(fsp=3), nullable=False, server_default=func.current_timestamp(3)
    )


class ApprovalRequest(Base):
    """4. 高危工具人工确认审批表（Human-in-the-Loop）。"""

    __tablename__ = "approval_requests"
    __table_args__ = (
        Index("idx_tenant_status_exp", "tenant_id", "status", "expires_at"),
        {"comment": "高危工具人工确认审批表"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    approval_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, comment="审批单号")
    execution_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, comment="关联执行流水号")
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="厂区/租户ID")
    requester_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="申请人ID")
    approver_id: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="审批主管ID")
    tool_name: Mapped[str] = mapped_column(String(100), nullable=False, comment="高危工具名")
    risk_summary: Mapped[str] = mapped_column(String(500), nullable=False, comment="风险摘要")
    status: Mapped[str] = mapped_column(
        Enum("PENDING", "APPROVED", "REJECTED", "EXPIRED", name="approval_status_enum"),
        nullable=False,
        default="PENDING",
        comment="审批状态",
    )
    decision_note: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="审批备注")
    expires_at: Mapped[datetime] = mapped_column(DATETIME(fsp=3), nullable=False, comment="过期时间")
    decided_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=3), nullable=True, comment="决策时间")
    created_at: Mapped[datetime] = mapped_column(
        DATETIME(fsp=3), nullable=False, server_default=func.current_timestamp(3)
    )


class MemoryCandidate(Base):
    """5. 长期记忆暂存与审核表。"""

    __tablename__ = "memory_candidates"
    __table_args__ = (
        UniqueConstraint("tenant_id", "user_id", "content_hash", name="uk_user_hash"),
        Index("idx_tenant_user_status", "tenant_id", "user_id", "status"),
        {"comment": "长期记忆暂存与审核表"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    candidate_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, comment="候选记忆ID")
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="厂区/租户ID")
    user_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="用户ID")
    session_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="会话ID")
    device_code: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="关联设备编号")
    category: Mapped[str] = mapped_column(String(32), nullable=False, comment="记忆分类")
    content: Mapped[str] = mapped_column(Text, nullable=False, comment="标准化候选记忆正文")
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False, comment="去重哈希")
    pii_flagged: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0, comment="是否命中敏感信息")
    status: Mapped[str] = mapped_column(
        Enum("PENDING", "CONFIRMED", "REJECTED", "BLOCKED_PII", name="memory_status_enum"),
        nullable=False,
        default="PENDING",
        comment="审核状态",
    )
    mem0_memory_id: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="Mem0 记忆ID")
    created_at: Mapped[datetime] = mapped_column(
        DATETIME(fsp=3), nullable=False, server_default=func.current_timestamp(3)
    )
    confirmed_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=3), nullable=True)


class AuditLog(Base):
    """6. 安全与行为全链路不可变审计表。"""

    __tablename__ = "audit_logs"
    __table_args__ = (
        Index("idx_tenant_time", "tenant_id", "created_at"),
        Index("idx_trace", "trace_id"),
        {"comment": "安全与行为全链路审计表"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    trace_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="全链路追踪ID")
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="厂区/租户ID")
    user_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="操作用户ID")
    action_type: Mapped[str] = mapped_column(String(64), nullable=False, comment="动作类型")
    target: Mapped[str] = mapped_column(String(128), nullable=False, comment="目标工具名或记忆ID")
    decision: Mapped[str] = mapped_column(
        Enum("ALLOW", "DENY", "REQUIRE_APPROVAL", name="audit_decision_enum"),
        nullable=False,
        comment="决策结果",
    )
    detail_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True, comment="脱敏审计详情")
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0, comment="耗时毫秒")
    created_at: Mapped[datetime] = mapped_column(
        DATETIME(fsp=3), nullable=False, server_default=func.current_timestamp(3)
    )


# ==========================================
# 第二部分：工业设备运维业务表（3 张）
# ==========================================


class Device(Base):
    """7. 工业设备台账表。"""

    __tablename__ = "devices"
    __table_args__ = (
        UniqueConstraint("tenant_id", "device_code", name="uk_tenant_device"),
        Index("idx_tenant_workshop", "tenant_id", "workshop"),
        {"comment": "工业设备台账表"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="所属厂区/租户")
    device_code: Mapped[str] = mapped_column(String(64), nullable=False, comment="设备编号")
    device_name: Mapped[str] = mapped_column(String(128), nullable=False, comment="设备名称")
    device_type: Mapped[str] = mapped_column(String(64), nullable=False, comment="设备类型")
    workshop: Mapped[str] = mapped_column(String(64), nullable=False, comment="所属车间")
    status: Mapped[str] = mapped_column(
        Enum("RUNNING", "WARNING", "MAINTENANCE", "STOPPED", name="device_status_enum"),
        nullable=False,
        default="RUNNING",
        comment="设备状态",
    )
    installed_at: Mapped[date] = mapped_column(Date, nullable=False, comment="投产日期")


class DeviceMetric(Base):
    """8. 设备运行指标与告警记录表。"""

    __tablename__ = "device_metrics"
    __table_args__ = (
        Index("idx_tenant_device_time", "tenant_id", "device_code", "recorded_at"),
        Index("idx_tenant_alarm", "tenant_id", "alarm_level", "recorded_at"),
        {"comment": "设备运行指标与告警记录表"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="所属厂区/租户")
    device_code: Mapped[str] = mapped_column(String(64), nullable=False, comment="设备编号")
    metric_type: Mapped[str] = mapped_column(
        Enum("TEMPERATURE", "VIBRATION", "CURRENT", "PRESSURE", name="metric_type_enum"),
        nullable=False,
        comment="指标类型",
    )
    metric_value: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False, comment="指标数值")
    unit: Mapped[str] = mapped_column(String(16), nullable=False, comment="指标单位")
    alarm_level: Mapped[str] = mapped_column(
        Enum("NORMAL", "WARN", "CRITICAL", name="alarm_level_enum"),
        nullable=False,
        default="NORMAL",
        comment="告警级别",
    )
    alarm_code: Mapped[str | None] = mapped_column(String(32), nullable=True, comment="标准故障代码")
    recorded_at: Mapped[datetime] = mapped_column(DATETIME(fsp=3), nullable=False, comment="采集时间")


class MaintenanceTicket(Base):
    """9. 工业维修工单表。"""

    __tablename__ = "maintenance_tickets"
    __table_args__ = (
        Index("idx_tenant_device_status", "tenant_id", "device_code", "status"),
        {"comment": "工业维修工单表"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    ticket_no: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, comment="维修工单号")
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="所属厂区/租户")
    device_code: Mapped[str] = mapped_column(String(64), nullable=False, comment="设备编号")
    creator_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="创建人ID")
    assignee_id: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="指派维修工程师ID")
    fault_summary: Mapped[str] = mapped_column(String(255), nullable=False, comment="故障现象摘要")
    root_cause: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="初步定位根因")
    priority: Mapped[str] = mapped_column(
        Enum("LOW", "MEDIUM", "HIGH", "URGENT", name="ticket_priority_enum"),
        nullable=False,
        default="MEDIUM",
        comment="优先级",
    )
    status: Mapped[str] = mapped_column(
        Enum("OPEN", "IN_PROGRESS", "RESOLVED", "CLOSED", name="ticket_status_enum"),
        nullable=False,
        default="OPEN",
        comment="工单状态",
    )
    execution_id: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="关联执行流水号")
    created_at: Mapped[datetime] = mapped_column(
        DATETIME(fsp=3), nullable=False, server_default=func.current_timestamp(3)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DATETIME(fsp=3),
        nullable=False,
        server_default=func.current_timestamp(3),
        onupdate=func.current_timestamp(3),
    )
