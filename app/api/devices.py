"""工业设备台账、传感器指标（含新鲜度校验）、维修工单与厂区总览只读查询接口（严格按 tenant_id 隔离）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import case, desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import db_session_dep, get_current_user
from app.infra.time_utils import compute_age_minutes, to_iso_shanghai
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
    DeviceStatus,
    MemoryStatus,
    TicketStatus,
    UserContext,
    UserRole,
)

router = APIRouter(prefix="/api/v1", tags=["设备与运维总览"])

_STALE_THRESHOLD_MINUTES = 120


@router.get("/overview", summary="获取当前厂区实时运维与治理 KPI 总览")
async def get_tenant_overview(
    user: UserContext = Depends(get_current_user),
    session: AsyncSession = Depends(db_session_dep),
) -> dict[str, object]:
    """按当前厂区租户通过条件聚合统计设备健康（含全部状态）、待审批高危单、记忆治理与工单指标。"""
    tid = user.tenant_id

    # 1. 设备台账单次条件聚合（覆盖 RUNNING / WARNING / MAINTENANCE / STOPPED 全部状态）
    dev_row = (
        await session.execute(
            select(
                func.count().label("total"),
                func.sum(case((Device.status == "RUNNING", 1), else_=0)).label("running"),
                func.sum(case((Device.status == "WARNING", 1), else_=0)).label("warning"),
                func.sum(case((Device.status == "MAINTENANCE", 1), else_=0)).label("maintenance"),
                func.sum(case((Device.status == "STOPPED", 1), else_=0)).label("stopped"),
            ).where(Device.tenant_id == tid)
        )
    ).one()

    # 2. 待审批高危单统计（主管看全厂区，非主管看本人申请）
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

    # 3. 在办维修工单统计（全厂区）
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

    # 4. 长期记忆候选表单次条件聚合（已确认共享经验按全厂区统计，待审/拦截按角色口径统计）
    mem_stmt = select(
        func.sum(case((MemoryCandidate.status == MemoryStatus.PENDING.value, 1), else_=0)).label(
            "pending"
        ),
        func.sum(case((MemoryCandidate.status == MemoryStatus.CONFIRMED.value, 1), else_=0)).label(
            "confirmed"
        ),
        func.sum(
            case((MemoryCandidate.status == MemoryStatus.BLOCKED_PII.value, 1), else_=0)
        ).label("blocked_pii"),
    ).where(MemoryCandidate.tenant_id == tid)
    if user.role != UserRole.ADMIN:
        mem_stmt = mem_stmt.where(
            or_(
                MemoryCandidate.user_id == user.user_id,
                MemoryCandidate.status == MemoryStatus.CONFIRMED.value,
            )
        )
    mem_row = (await session.execute(mem_stmt)).one()

    # 5. 安全审计记录总数（主管全厂区，非主管本人）
    audit_stmt = select(func.count()).select_from(AuditLog).where(AuditLog.tenant_id == tid)
    if user.role != UserRole.ADMIN:
        audit_stmt = audit_stmt.where(AuditLog.user_id == user.user_id)
    audit_total = int(await session.scalar(audit_stmt) or 0)

    scope_desc = "全厂区统计（主管视角）" if user.role == UserRole.ADMIN else "设备/工单/共享记忆为全厂区，待审批与审计为本人口径"

    return {
        "tenant_id": tid,
        "role": user.role.value,
        "scope_note": scope_desc,
        "device_total": int(dev_row.total or 0),
        "device_running": int(dev_row.running or 0),
        "device_warning": int(dev_row.warning or 0),
        "device_maintenance": int(dev_row.maintenance or 0),
        "device_stopped": int(dev_row.stopped or 0),
        "pending_approvals": pending_approvals,
        "open_tickets": open_tickets,
        "pending_memories": int(mem_row.pending or 0),
        "confirmed_memories": int(mem_row.confirmed or 0),
        "blocked_pii_memories": int(mem_row.blocked_pii or 0),
        "audit_total": audit_total,
    }


@router.get("/devices", summary="查询当前厂区的工业设备台账列表")
async def list_devices(
    device_status: DeviceStatus | None = Query(default=None, alias="status", description="设备状态过滤"),
    workshop: str | None = Query(default=None, description="所属车间关键词过滤"),
    user: UserContext = Depends(get_current_user),
    session: AsyncSession = Depends(db_session_dep),
) -> list[dict[str, object]]:
    """仅返回当前 JWT 所属厂区租户的设备台账；非法 status 参数自动返回 422。"""
    stmt = select(Device).where(Device.tenant_id == user.tenant_id)
    if device_status is not None:
        stmt = stmt.where(Device.status == device_status.value)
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


@router.get("/devices/{device_code}/metrics", summary="查询当前厂区指定设备的传感器指标与数据新鲜度")
async def get_device_metrics(
    device_code: str,
    alarm_only: bool = Query(default=False, description="是否仅返回告警记录"),
    limit: int = Query(default=30, ge=1, le=100),
    user: UserContext = Depends(get_current_user),
    session: AsyncSession = Depends(db_session_dep),
) -> dict[str, object]:
    """严格校验设备归属当前租户后返回最新指标明细、数据新鲜度与带时区 ISO 时间戳。"""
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

    latest_dt = rows[0].recorded_at if rows else None
    age_minutes = compute_age_minutes(latest_dt)
    is_stale = age_minutes is not None and age_minutes > _STALE_THRESHOLD_MINUTES

    return {
        "device": {
            "device_code": device.device_code,
            "device_name": device.device_name,
            "device_type": device.device_type,
            "workshop": device.workshop,
            "status": device.status,
            "installed_at": device.installed_at.isoformat(),
        },
        "latest_recorded_at": to_iso_shanghai(latest_dt),
        "data_age_minutes": age_minutes,
        "is_stale": is_stale,
        "metrics": [
            {
                "id": m.id,
                "metric_type": m.metric_type,
                "metric_value": float(m.metric_value),
                "unit": m.unit,
                "alarm_level": m.alarm_level,
                "alarm_code": m.alarm_code,
                "recorded_at": to_iso_shanghai(m.recorded_at),
            }
            for m in rows
        ],
    }


@router.get("/tickets", summary="查询当前厂区的工业维修工单列表")
async def list_maintenance_tickets(
    device_code: str | None = Query(default=None, description="按设备编号过滤"),
    ticket_status: TicketStatus | None = Query(default=None, alias="status", description="按工单状态过滤"),
    limit: int = Query(default=50, ge=1, le=200),
    user: UserContext = Depends(get_current_user),
    session: AsyncSession = Depends(db_session_dep),
) -> list[dict[str, object]]:
    """按当前厂区租户隔离返回维修工单（非法 status 参数自动返回 422）。"""
    stmt = select(MaintenanceTicket).where(MaintenanceTicket.tenant_id == user.tenant_id)
    if device_code:
        stmt = stmt.where(MaintenanceTicket.device_code == device_code.strip().upper())
    if ticket_status is not None:
        stmt = stmt.where(MaintenanceTicket.status == ticket_status.value)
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
            "created_at": to_iso_shanghai(t.created_at),
        }
        for t in rows
    ]
