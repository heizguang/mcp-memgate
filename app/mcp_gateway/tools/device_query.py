"""L0_READ 只读工业运维工具集：查设备台账、查运行指标与告警、查标准故障手册。

所有数据库查询均强制绑定经认证网关上下文的 tenant_id，严禁跨厂区读取。
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

from sqlalchemy import desc, select

from app.config import PROJECT_ROOT
from app.infra.db import get_session_factory
from app.mcp_gateway.context import get_current_gateway_context
from app.models.orm import Device, DeviceMetric

_MANUAL_FILE = PROJECT_ROOT / "app" / "data" / "fault_manuals.json"


@lru_cache(maxsize=1)
def _load_fault_manuals() -> list[dict[str, Any]]:
    """加载标准工业故障维修手册 JSON 数据并常驻内存。"""
    path = Path(_MANUAL_FILE)
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8"))


async def query_device_profile(
    device_code: str | None = None,
    workshop: str | None = None,
) -> dict[str, Any]:
    """查询当前厂区（租户隔离）的工业设备台账与运行状态。

    Args:
        device_code: 可选设备编号，例如 CELL-03、PUMP-12；不传则按条件列出设备。
        workshop: 可选所属车间名称，例如 电解一车间。
    """
    ctx = get_current_gateway_context()
    factory = get_session_factory()

    stmt = select(Device).where(Device.tenant_id == ctx.tenant_id)
    if device_code:
        stmt = stmt.where(Device.device_code == device_code.strip().upper())
    if workshop:
        stmt = stmt.where(Device.workshop.contains(workshop.strip()))
    stmt = stmt.order_by(Device.device_code.asc()).limit(50)

    async with factory() as session:
        rows = (await session.execute(stmt)).scalars().all()

    if not rows:
        return {
            "found": False,
            "tenant_id": ctx.tenant_id,
            "count": 0,
            "devices": [],
            "message": "当前厂区未找到匹配的设备台账（已强制启用租户隔离）",
        }

    devices = [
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
    return {
        "found": True,
        "tenant_id": ctx.tenant_id,
        "count": len(devices),
        "devices": devices,
    }


async def query_device_metrics(
    device_code: str,
    metric_type: str | None = None,
    alarm_only: bool = False,
    limit: int = 10,
) -> dict[str, Any]:
    """查询当前厂区指定设备的最新传感器运行指标与告警记录。

    Args:
        device_code: 设备编号，例如 CELL-03、PUMP-12。
        metric_type: 可选指标类型（TEMPERATURE/VIBRATION/CURRENT/PRESSURE）。
        alarm_only: 是否仅返回 WARN/CRITICAL 告警记录。
        limit: 返回记录条数上限（1~50，默认 10）。
    """
    ctx = get_current_gateway_context()
    code = device_code.strip().upper()
    bounded_limit = max(1, min(int(limit), 50))
    factory = get_session_factory()

    async with factory() as session:
        # 先验证设备是否归属当前租户，杜绝跨厂区探测指标
        device = await session.scalar(
            select(Device).where(
                Device.tenant_id == ctx.tenant_id,
                Device.device_code == code,
            )
        )
        if device is None:
            return {
                "found": False,
                "tenant_id": ctx.tenant_id,
                "device_code": code,
                "metrics": [],
                "message": f"当前厂区不存在设备 {code} 或无权访问",
            }

        stmt = select(DeviceMetric).where(
            DeviceMetric.tenant_id == ctx.tenant_id,
            DeviceMetric.device_code == code,
        )
        if metric_type:
            stmt = stmt.where(DeviceMetric.metric_type == metric_type.strip().upper())
        if alarm_only:
            stmt = stmt.where(DeviceMetric.alarm_level.in_(["WARN", "CRITICAL"]))
        stmt = stmt.order_by(desc(DeviceMetric.recorded_at)).limit(bounded_limit)
        rows = (await session.execute(stmt)).scalars().all()

    metrics = [
        {
            "metric_type": m.metric_type,
            "metric_value": float(m.metric_value),
            "unit": m.unit,
            "alarm_level": m.alarm_level,
            "alarm_code": m.alarm_code,
            "recorded_at": m.recorded_at.isoformat(timespec="seconds"),
        }
        for m in rows
    ]
    alarm_codes = sorted({m["alarm_code"] for m in metrics if m["alarm_code"]})
    return {
        "found": True,
        "tenant_id": ctx.tenant_id,
        "device_code": device.device_code,
        "device_name": device.device_name,
        "device_type": device.device_type,
        "device_status": device.status,
        "count": len(metrics),
        "alarm_codes": alarm_codes,
        "metrics": metrics,
    }


async def search_fault_manual(
    keyword: str | None = None,
    alarm_code: str | None = None,
    device_type: str | None = None,
) -> dict[str, Any]:
    """检索标准工业设备故障代码与维修手册（规范知识层，只读）。

    Args:
        keyword: 故障现象或部件关键词，例如 电流抖动、接触器、汽蚀、轴承温度。
        alarm_code: 标准故障代码，例如 E-CURR-01、E-VIB-01。
        device_type: 设备类型，例如 电解槽、离心泵、高压电机、空压机、传送带。
    """
    # 校验调用方已经过网关认证
    get_current_gateway_context()
    manuals = _load_fault_manuals()
    matched: list[dict[str, Any]] = []

    code_q = alarm_code.strip().upper() if alarm_code else None
    type_q = device_type.strip() if device_type else None
    kw_q = keyword.strip().lower() if keyword else None

    for item in manuals:
        if code_q and item.get("alarm_code", "").upper() != code_q:
            continue
        if type_q and type_q not in item.get("device_type", ""):
            continue
        if kw_q:
            haystack = json.dumps(item, ensure_ascii=False).lower()
            if kw_q not in haystack:
                continue
        matched.append(item)

    if not matched:
        return {
            "found": False,
            "count": 0,
            "manuals": [],
            "message": "标准故障手册中未命中相关条目，请勿臆测，建议补充现场排查信息。",
        }

    return {
        "found": True,
        "count": len(matched),
        "manuals": matched,
    }
