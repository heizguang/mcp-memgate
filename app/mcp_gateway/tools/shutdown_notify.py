"""L2_HIGH_RISK 高危工业生产操作工具定义与审批通过后的执行器。

包含：
1. `dispatch_shutdown_notice`：下发设备停机检修通知；
2. `request_spare_parts_purchase`：发起大额备件采购申请。

所有调用均由 FastMCP PolicyMiddleware 确定性阻断并落库生成人工审批单，
绝不由大模型直接触发；仅在车间主管（admin）批准且未过期后，由 ARQ Worker 恢复执行。
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select

from app.infra.db import db_transaction
from app.infra.time_utils import now_shanghai
from app.models.orm import Device


async def dispatch_shutdown_notice(
    device_code: str,
    reason: str,
    estimated_hours: float = 2.0,
    notify_workshop: bool = True,
) -> dict[str, Any]:
    """下发工业设备停机检修通知（L2_HIGH_RISK 高危操作，强制人工审批）。

    Args:
        device_code: 拟停机检修设备编号，例如 CELL-03。
        reason: 停机检修原因与安全风险说明。
        estimated_hours: 预计停机检修时长（小时），默认 2.0。
        notify_workshop: 是否同步广播通知所属车间调度。
    """
    raise RuntimeError(
        "dispatch_shutdown_notice 属于 L2 高危操作，必须经 FastMCP 权限网关拦截审批后异步恢复执行"
    )


async def request_spare_parts_purchase(
    device_code: str,
    part_name: str,
    quantity: int,
    estimated_cost_cny: float,
    urgency_reason: str,
) -> dict[str, Any]:
    """发起大额工业备件采购申请（L2_HIGH_RISK 高危操作，强制人工审批）。

    Args:
        device_code: 关联设备编号，例如 MOTOR-02。
        part_name: 备件名称与型号规格。
        quantity: 申购数量（正整数）。
        estimated_cost_cny: 预估采购总金额（人民币元）。
        urgency_reason: 紧急申购说明与故障依据。
    """
    raise RuntimeError(
        "request_spare_parts_purchase 属于 L2 高危操作，必须经 FastMCP 权限网关拦截审批后异步恢复执行"
    )


async def execute_dispatch_shutdown_notice(
    *,
    tenant_id: str,
    user_id: str,
    execution_id: str,
    args: dict[str, Any],
) -> dict[str, Any]:
    """主管批准后执行：将设备状态更新为 MAINTENANCE 并生成停机检修通知回执。"""
    device_code = str(args["device_code"]).strip().upper()
    reason = str(args["reason"]).strip()
    estimated_hours = float(args.get("estimated_hours", 2.0))
    notify_workshop = bool(args.get("notify_workshop", True))

    async with db_transaction() as session:
        device = await session.scalar(
            select(Device).where(
                Device.tenant_id == tenant_id,
                Device.device_code == device_code,
            )
        )
        if device is None:
            raise ValueError(f"租户 {tenant_id} 不存在设备 {device_code}，无法执行停机通知")

        previous_status = device.status
        device.status = "MAINTENANCE"
        workshop = device.workshop
        device_name = device.device_name

    notice_no = f"SD-{now_shanghai().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6].upper()}"
    return {
        "notice_no": notice_no,
        "execution_id": execution_id,
        "device_code": device_code,
        "device_name": device_name,
        "workshop": workshop,
        "previous_status": previous_status,
        "current_status": "MAINTENANCE",
        "estimated_hours": estimated_hours,
        "notify_workshop": notify_workshop,
        "reason": reason,
        "dispatched_by": user_id,
        "message": f"审批通过并已下发停机检修通知 {notice_no}，设备 {device_code} 已切入 MAINTENANCE 状态",
    }


async def execute_request_spare_parts_purchase(
    *,
    tenant_id: str,
    user_id: str,
    execution_id: str,
    args: dict[str, Any],
) -> dict[str, Any]:
    """主管批准后执行：生成正式大额备件采购单回执。"""
    device_code = str(args["device_code"]).strip().upper()
    part_name = str(args["part_name"]).strip()
    quantity = int(args["quantity"])
    estimated_cost_cny = float(args["estimated_cost_cny"])
    urgency_reason = str(args["urgency_reason"]).strip()

    async with db_transaction() as session:
        device = await session.scalar(
            select(Device).where(
                Device.tenant_id == tenant_id,
                Device.device_code == device_code,
            )
        )
        if device is None:
            raise ValueError(f"租户 {tenant_id} 不存在设备 {device_code}，无法提交备件采购单")
        workshop = device.workshop

    po_no = f"PO-{now_shanghai().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6].upper()}"
    return {
        "purchase_order_no": po_no,
        "execution_id": execution_id,
        "device_code": device_code,
        "workshop": workshop,
        "part_name": part_name,
        "quantity": quantity,
        "estimated_cost_cny": estimated_cost_cny,
        "urgency_reason": urgency_reason,
        "requester_id": user_id,
        "message": f"审批通过并已生成备件采购申请单 {po_no}（预估金额 ¥{estimated_cost_cny:,.2f}）",
    }
