"""工业设备台账、传感器指标、维修工单与厂区总览只读查询接口（严格按 tenant_id 隔离）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import db_session_dep, get_current_user
from app.models.orm import (
    ApprovalRequest,
    AuditLog,
    Device,
    DeviceMetric,
    MaintenanceTicket,
    MemoryCandidate,
)
from app.models.schemas import (
    ApprovalStatus,
    MemoryStatus,
    UserContext,
    UserRole,
)

router = APIRouter(prefix="/api/v1", tags=["设备与运维总览"])


@router.get("/overview", summary="获取当前厂区实时运维与治理 KPI 总览")
async def get_tenant_overview(
    user: UserContext = Depends(get_current_user),
    session: AsyncSession = Depends(db_session_dep),
) -> dict[str, object]:
    """按当前厂区租户统计设备健康、待审批高危单、长期记忆治理与工单指标。"""
    tid = user.tenant_id

    device_total = int(
        await session.scalar(select(func.count()).select_from(Device).where(Device.tenant_id == tid))
        or 0
    )
    device_warning = int(
        await session.scalar(
            select(func.count())
            .select_from(Device)
            .where(Device.tenant_id == tid, Device.status == "WARNING")
        )
        or 0
    )
    device_maintenance = int(
        await session.scalar(
            select(func.count())
            .select_from(Device)
            .where(Device.tenant_id == tid, Device.status == "MAINTENANCE")
        )
        or 0
    )

    appr_stmt = (
        select(func.count())
        .select_from(ApprovalRequest)
        .where(
            ApprovalRequest.tenant_id == tid,
            ApprovalRequest.status == ApprovalStatus.PENDING.value,
        )
    )
    if user.role != UserRole.ADMIN:
        appr_stmt = appr_stmt.where(ApprovalRequest.requester_id == user.user_id)
    pending_approvals = int(await session.scalar(appr_stmt) or 0)

    open_tickets = int(
        await session.scalar(
            select(func.count())
            .select_from(MaintenanceTicket)
            .where(
                MaintenanceTicket.tenant_id == tid,
                MaintenanceTicket.status.in_(["OPEN", "IN_PROGRESS"]),
            )
        )
        or 0
    )

    def _mem_count_stmt(mem_status: MemoryStatus):
        stmt = (
            select(func.count())
            .select_from(MemoryCandidate)
            .where(
                MemoryCandidate.tenant_id == tid,
                MemoryCandidate.status == mem_status.value,
            )
        )
        if user.role != UserRole.ADMIN:
            stmt = stmt.where(MemoryCandidate.user_id == user.user_id)
        return stmt

    pending_memories = int(await session.scalar(_mem_count_stmt(MemoryStatus.PENDING)) or 0)
    confirmed_memories = int(await session.scalar(_mem_count_stmt(MemoryStatus.CONFIRMED)) or 0)
    blocked_pii_memories = int(await session.scalar(_mem_count_stmt(MemoryStatus.BLOCKED_PII)) or 0)

    audit_stmt = select(func.count()).select_from(AuditLog).where(AuditLog.tenant_id == tid)
    if user.role != UserRole.ADMIN:
        audit_stmt = audit_stmt.where(AuditLog.user_id == user.user_id)
    audit_total = int(await session.scalar(audit_stmt) or 0)

    return {
        "tenant_id": tid,
        "role": user.role.value,
        "device_total": device_total,
        "device_warning": device_warning,
        "device_maintenance": device_maintenance,
        "pending_approvals": pending_approvals,
        "open_tickets": open_tickets,
        "pending_memories": pending_memories,
        "confirmed_memories": confirmed_memories,
        "blocked_pii_memories": blocked_pii_memories,
        "audit_total": audit_total,
    }


@router.get("/devices", summary="查询当前厂区的工业设备台账列表")
async def list_devices(
    device_status: str | None = Query(default=None, alias="status", description="设备状态过滤"),
    workshop: str | None = Query(default=None, description="所属车间关键词过滤"),
    user: UserContext = Depends(get_current_user),
    session: AsyncSession = Depends(db_session_dep),
) -> list[dict[str, object]]:
    """仅返回当前 JWT 所属厂区租户的设备台账。"""
    stmt = select(Device).where(Device.tenant_id == user.tenant_id)
    if device_status:
        stmt = stmt.where(Device.status == device_status.strip().upper())
    if workshop:
        stmt = stmt.where(Device.workshop.contains(workshop.strip()))
    stmt = stmt.order_by(Device.device_code.asc())
    rows = (await session.execute(stmt)).scalars().all()
    return [
        {
            "device_code": d.device_code,
            "device_name": d.device_name,
            "device_type": d.device_type,
            "workshop": d.workshop,
            "status": d.status,
            "installed_at": d.installed_at.isoformat(),
        }
        for d in rows
    ]


@router.get("/devices/{device_code}/metrics", summary="查询当前厂区指定设备的传感器指标与告警历史")
async def get_device_metrics(
    device_code: str,
    alarm_only: bool = Query(default=False, description="是否仅返回告警记录"),
    limit: int = Query(default=20, ge=1, le=100),
    user: UserContext = Depends(get_current_user),
    session: AsyncSession = Depends(db_session_dep),
) -> dict[str, object]:
    """严格校验设备归属当前租户后返回最新指标明细，防止跨厂区越权探测。"""
    code = device_code.strip().upper()
    device = await session.scalar(
        select(Device).where(Device.tenant_id == user.tenant_id, Device.device_code == code)
    )
    if device is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"当前厂区（{user.tenant_id}）不存在设备 {code} 或无权访问",
        )

    stmt = select(DeviceMetric).where(
        DeviceMetric.tenant_id == user.tenant_id,
        DeviceMetric.device_code == code,
    )
    if alarm_only:
        stmt = stmt.where(DeviceMetric.alarm_level.in_(["WARN", "CRITICAL"]))
    stmt = stmt.order_by(desc(DeviceMetric.recorded_at)).limit(limit)
    rows = (await session.execute(stmt)).scalars().all()

    return {
        "device": {
            "device_code": device.device_code,
            "device_name": device.device_name,
            "device_type": device.device_type,
            "workshop": device.workshop,
            "status": device.status,
            "installed_at": device.installed_at.isoformat(),
        },
        "metrics": [
            {
                "id": m.id,
                "metric_type": m.metric_type,
                "metric_value": float(m.metric_value),
                "unit": m.unit,
                "alarm_level": m.alarm_level,
                "alarm_code": m.alarm_code,
                "recorded_at": m.recorded_at.isoformat(timespec="seconds"),
            }
            for m in rows
        ],
    }


@router.get("/tickets", summary="查询当前厂区的工业维修工单列表")
async def list_maintenance_tickets(
    device_code: str | None = Query(default=None, description="按设备编号过滤"),
    ticket_status: str | None = Query(default=None, alias="status", description="按工单状态过滤"),
    limit: int = Query(default=50, ge=1, le=200),
    user: UserContext = Depends(get_current_user),
    session: AsyncSession = Depends(db_session_dep),
) -> list[dict[str, object]]:
    """按当前厂区租户隔离返回维修工单（含 ARQ 异步派单结果）。"""
    stmt = select(MaintenanceTicket).where(MaintenanceTicket.tenant_id == user.tenant_id)
    if device_code:
        stmt = stmt.where(MaintenanceTicket.device_code == device_code.strip().upper())
    if ticket_status:
        stmt = stmt.where(MaintenanceTicket.status == ticket_status.strip().upper())
    stmt = stmt.order_by(desc(MaintenanceTicket.created_at)).limit(limit)
    rows = (await session.execute(stmt)).scalars().all()
    return [
        {
            "ticket_no": t.ticket_no,
            "device_code": t.device_code,
            "creator_id": t.creator_id,
            "assignee_id": t.assignee_id,
            "fault_summary": t.fault_summary,
            "root_cause": t.root_cause,
            "priority": t.priority,
            "status": t.status,
            "execution_id": t.execution_id,
            "created_at": t.created_at.isoformat(timespec="seconds"),
        }
        for t in rows
    ]
