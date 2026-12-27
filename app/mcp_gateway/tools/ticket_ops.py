"""L1_WRITE 工业维修工单工具定义与后台异步执行器。

MCP 工具调用入口会被 PolicyMiddleware 统一拦截做权限、限流与幂等键防重落库；
实际的工单落库动作由 ARQ Worker 调用 `execute_create_maintenance_ticket` 异步完成。
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select

from app.infra.db import db_transaction
from app.infra.time_utils import now_shanghai
from app.models.orm import Device, MaintenanceTicket

_VALID_PRIORITIES = {"LOW", "MEDIUM", "HIGH", "URGENT"}


async def create_maintenance_ticket(
    device_code: str,
    fault_summary: str,
    root_cause: str = "",
    priority: str = "MEDIUM",
    assignee_id: str | None = None,
) -> dict[str, Any]:
    """异步创建标准化工业设备维修工单（L1_WRITE，需 operator/admin 角色且强制幂等防重）。

    Args:
        device_code: 故障设备编号，例如 CELL-03、PUMP-12。
        fault_summary: 故障现象简明摘要（必填）。
        root_cause: 初步定位根因说明。
        priority: 优先级，可选 LOW / MEDIUM / HIGH / URGENT，默认 MEDIUM。
        assignee_id: 可选指派维修工程师用户ID。
    """
    # 正常经由 FastMCP 网关调用时，本函数会在 PolicyMiddleware 阶段被拦截为 QUEUED 状态异步入队；
    # 若绕过中间件直接调用，则明确拒绝，确保写操作绝不脱离权限网关执行。
    raise RuntimeError(
        "create_maintenance_ticket 必须通过 FastMCP PolicyMiddleware 权限网关调用，禁止旁路直调"
    )


async def execute_create_maintenance_ticket(
    *,
    tenant_id: str,
    user_id: str,
    execution_id: str,
    args: dict[str, Any],
) -> dict[str, Any]:
    """供 ARQ Worker 调用的幂等工单落库执行器。"""
    device_code = str(args["device_code"]).strip().upper()
    fault_summary = str(args["fault_summary"]).strip()[:255]
    root_cause_raw = str(args.get("root_cause") or "").strip()
    root_cause = root_cause_raw[:255] if root_cause_raw else None
    priority = str(args.get("priority") or "MEDIUM").strip().upper()
    if priority not in _VALID_PRIORITIES:
        priority = "MEDIUM"
    assignee_id = args.get("assignee_id")

    async with db_transaction() as session:
        # 1. 按 execution_id 二次幂等防重（Worker 重试时绝不重复建单）
        existing = await session.scalar(
            select(MaintenanceTicket).where(
                MaintenanceTicket.tenant_id == tenant_id,
                MaintenanceTicket.execution_id == execution_id,
            )
        )
        if existing is not None:
            return {
                "ticket_no": existing.ticket_no,
                "device_code": existing.device_code,
                "priority": existing.priority,
                "status": existing.status,
                "idempotent_reused": True,
                "message": "命中执行流水号幂等保护，返回已创建维修工单",
            }

        # 2. 再次校验设备归属当前租户
        device = await session.scalar(
            select(Device).where(
                Device.tenant_id == tenant_id,
                Device.device_code == device_code,
            )
        )
        if device is None:
            raise ValueError(f"租户 {tenant_id} 不存在设备 {device_code}，无法创建维修工单")

        stamp = now_shanghai().strftime("%Y%m%d%H%M%S")
        ticket_no = f"WO-{stamp}-{uuid.uuid4().hex[:6].upper()}"
        ticket = MaintenanceTicket(
            ticket_no=ticket_no,
            tenant_id=tenant_id,
            device_code=device_code,
            creator_id=user_id,
            assignee_id=str(assignee_id) if assignee_id else None,
            fault_summary=fault_summary,
            root_cause=root_cause,
            priority=priority,
            status="OPEN",
            execution_id=execution_id,
        )
        session.add(ticket)

    return {
        "ticket_no": ticket_no,
        "device_code": device_code,
        "priority": priority,
        "status": "OPEN",
        "idempotent_reused": False,
        "message": f"已成功创建维修工单 {ticket_no}",
    }
