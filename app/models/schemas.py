"""全局 Pydantic v2 数据结构与接口契约定义。"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_serializer

from app.infra.time_utils import to_iso_shanghai


class UserRole(str, Enum):
    """三级运维角色枚举。"""

    VIEWER = "viewer"
    OPERATOR = "operator"
    ADMIN = "admin"


class RiskLevel(str, Enum):
    """MCP 工具三级风险枚举。"""

    L0_READ = "L0_READ"
    L1_WRITE = "L1_WRITE"
    L2_HIGH_RISK = "L2_HIGH_RISK"


class ExecutionStatus(str, Enum):
    """工具执行状态机枚举。"""

    PENDING_APPROVAL = "PENDING_APPROVAL"
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"


class ApprovalStatus(str, Enum):
    """高危操作审批状态枚举。"""

    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"


class MemoryStatus(str, Enum):
    """长期记忆候选审核状态枚举。"""

    PENDING = "PENDING"
    CONFIRMED = "CONFIRMED"
    REJECTED = "REJECTED"
    BLOCKED_PII = "BLOCKED_PII"


class AuditDecision(str, Enum):
    """安全策略审计决策枚举。"""

    ALLOW = "ALLOW"
    DENY = "DENY"
    REQUIRE_APPROVAL = "REQUIRE_APPROVAL"


class DeviceStatus(str, Enum):
    """工业设备运行状态枚举。"""

    RUNNING = "RUNNING"
    WARNING = "WARNING"
    MAINTENANCE = "MAINTENANCE"
    STOPPED = "STOPPED"


class TicketStatus(str, Enum):
    """工业维修工单状态枚举。"""

    OPEN = "OPEN"
    IN_PROGRESS = "IN_PROGRESS"
    RESOLVED = "RESOLVED"
    CLOSED = "CLOSED"


class UserContext(BaseModel):
    """当前请求已认证的用户与租户上下文。"""

    tenant_id: str = Field(..., description="厂区/租户ID")
    user_id: str = Field(..., description="业务用户ID")
    username: str = Field(..., description="用户名")
    role: UserRole = Field(..., description="用户角色")
    trace_id: str = Field(..., description="全链路追踪ID")


class ChatStreamRequest(BaseModel):
    """SSE 流式对话请求体。"""

    session_id: str = Field(..., min_length=1, max_length=64, description="会话ID")
    message: str = Field(..., min_length=1, max_length=4000, description="用户输入消息")
    device_code: str | None = Field(default=None, max_length=64, description="可选关联设备编号")


class SSEEvent(BaseModel):
    """统一 SSE 推送事件格式。"""

    event: str = Field(..., description="事件类型：thinking/tool_call/approval_required/token/done/error")
    trace_id: str = Field(..., description="全链路追踪ID")
    data: dict[str, Any] = Field(default_factory=dict, description="事件载荷")


class ApprovalDecisionRequest(BaseModel):
    """车间主管高危审批决策请求体。"""

    decision: str = Field(..., pattern="^(approve|reject)$", description="审批动作：approve 或 reject")
    note: str | None = Field(default=None, max_length=255, description="审批说明备注")


class ApprovalRequestOut(BaseModel):
    """审批单输出模型。"""

    model_config = ConfigDict(from_attributes=True)

    approval_id: str
    execution_id: str
    tenant_id: str
    requester_id: str
    approver_id: str | None
    tool_name: str
    risk_summary: str
    status: ApprovalStatus
    decision_note: str | None
    expires_at: datetime
    decided_at: datetime | None
    created_at: datetime

    @field_serializer("expires_at", "decided_at", "created_at")
    def _serialize_dt(self, value: datetime | None) -> str | None:
        return to_iso_shanghai(value)


class MemoryCandidateOut(BaseModel):
    """长期记忆候选输出模型。"""

    model_config = ConfigDict(from_attributes=True)

    candidate_id: str
    tenant_id: str
    user_id: str
    session_id: str
    device_code: str | None
    category: str
    content: str
    pii_flagged: bool
    status: MemoryStatus
    mem0_memory_id: str | None
    created_at: datetime
    confirmed_at: datetime | None

    @field_serializer("created_at", "confirmed_at")
    def _serialize_dt(self, value: datetime | None) -> str | None:
        return to_iso_shanghai(value)


class AuditLogOut(BaseModel):
    """审计日志输出模型。"""

    model_config = ConfigDict(from_attributes=True)

    id: int
    trace_id: str
    tenant_id: str
    user_id: str
    action_type: str
    target: str
    decision: AuditDecision
    detail_json: dict[str, Any] | None
    latency_ms: int
    created_at: datetime

    @field_serializer("created_at")
    def _serialize_dt(self, value: datetime | None) -> str | None:
        return to_iso_shanghai(value)
