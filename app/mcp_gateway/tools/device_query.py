"""L0_READ 只读工业运维工具集：查设备台账、查运行指标摘要与告警、查标准故障手册。

所有数据库查询均强制绑定经认证网关上下文的 tenant_id，严禁跨厂区读取。
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from sqlalchemy import desc, select

from app.config import PROJECT_ROOT
from app.infra.db import get_session_factory
from app.infra.time_utils import compute_age_minutes, to_iso_shanghai
from app.mcp_gateway.context import get_current_gateway_context
from app.models.orm import Device, DeviceMetric

_MANUAL_FILE = PROJECT_ROOT / "app" / "data" / "fault_manuals.json"
_KW_SPLIT_RE = re.compile(r"[\s,，。；;、/|()（）:：]+")
_STALE_THRESHOLD_MINUTES = 120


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
    """查询当前厂区指定设备的最新传感器运行指标摘要、新鲜度与告警记录。

    Args:
        device_code: 设备编号，例如 CELL-03、PUMP-12。
        metric_type: 可选指标类型（TEMPERATURE/VIBRATION/CURRENT/PRESSURE）。
        alarm_only: 是否仅返回 WARN/CRITICAL 告警记录。
        limit: 返回原始明细条数上限（1~30，默认 10，同时附带按指标类型聚合的统计摘要）。
    """
    ctx = get_current_gateway_context()
    code = device_code.strip().upper()
    bounded_limit = max(1, min(int(limit), 30))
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
        # 拉取最多 40 条用于计算统计摘要，仅返回前 bounded_limit 条精简明细控制 Token 消耗
        stmt = stmt.order_by(desc(DeviceMetric.recorded_at)).limit(max(bounded_limit, 40))
        rows = (await session.execute(stmt)).scalars().all()

    latest_dt = rows[0].recorded_at if rows else None
    age_minutes = compute_age_minutes(latest_dt)
    is_stale = age_minutes is not None and age_minutes > _STALE_THRESHOLD_MINUTES

    # 按 metric_type 生成高信息密度统计摘要，避免把大段冗余明细塞进 LLM 上下文
    summary_by_type: dict[str, dict[str, Any]] = {}
    for m in rows:
        val = float(m.metric_value)
        bucket = summary_by_type.get(m.metric_type)
        if bucket is None:
            bucket = {
                "metric_type": m.metric_type,
                "unit": m.unit,
                "latest_value": val,
                "latest_alarm_level": m.alarm_level,
                "latest_recorded_at": to_iso_shanghai(m.recorded_at),
                "min_value": val,
                "max_value": val,
                "sum_value": val,
                "count": 1,
                "warn_count": 1 if m.alarm_level == "WARN" else 0,
                "critical_count": 1 if m.alarm_level == "CRITICAL" else 0,
                "alarm_codes": [m.alarm_code] if m.alarm_code else [],
            }
            summary_by_type[m.metric_type] = bucket
        else:
            bucket["min_value"] = min(bucket["min_value"], val)
            bucket["max_value"] = max(bucket["max_value"], val)
            bucket["sum_value"] += val
            bucket["count"] += 1
            if m.alarm_level == "WARN":
                bucket["warn_count"] += 1
            elif m.alarm_level == "CRITICAL":
                bucket["critical_count"] += 1
            if m.alarm_code and m.alarm_code not in bucket["alarm_codes"]:
                bucket["alarm_codes"].append(m.alarm_code)

    metric_summary: list[dict[str, Any]] = []
    for bucket in summary_by_type.values():
        cnt = bucket["count"]
        metric_summary.append(
            {
                "metric_type": bucket["metric_type"],
                "unit": bucket["unit"],
                "latest_value": bucket["latest_value"],
                "latest_alarm_level": bucket["latest_alarm_level"],
                "latest_recorded_at": bucket["latest_recorded_at"],
                "min_value": round(bucket["min_value"], 2),
                "max_value": round(bucket["max_value"], 2),
                "avg_value": round(bucket["sum_value"] / cnt, 2),
                "sample_count": cnt,
                "warn_count": bucket["warn_count"],
                "critical_count": bucket["critical_count"],
                "alarm_codes": sorted(bucket["alarm_codes"]),
            }
        )

    compact_rows = rows[: min(bounded_limit, 10)]
    metrics = [
        {
            "metric_type": m.metric_type,
            "metric_value": float(m.metric_value),
            "unit": m.unit,
            "alarm_level": m.alarm_level,
            "alarm_code": m.alarm_code,
            "recorded_at": to_iso_shanghai(m.recorded_at),
        }
        for m in compact_rows
    ]
    alarm_codes = sorted({m.alarm_code for m in rows if m.alarm_code})

    if age_minutes is None:
        freshness_note = "暂无传感器采集记录"
    elif is_stale:
        freshness_note = f"注意：最新采集数据距今约 {age_minutes} 分钟（已超过 2 小时阈值，请勿描述为实时数据）"
    else:
        freshness_note = f"数据新鲜（最新采集距今约 {age_minutes} 分钟）"

    return {
        "found": True,
        "tenant_id": ctx.tenant_id,
        "device_code": device.device_code,
        "device_name": device.device_name,
        "device_type": device.device_type,
        "device_status": device.status,
        "latest_recorded_at": to_iso_shanghai(latest_dt),
        "data_age_minutes": age_minutes,
        "is_stale": is_stale,
        "freshness_note": freshness_note,
        "count": len(metrics),
        "total_sampled": len(rows),
        "alarm_codes": alarm_codes,
        "metric_summary": metric_summary,
        "metrics": metrics,
    }


async def search_fault_manual(
    keyword: str | None = None,
    alarm_code: str | None = None,
    device_type: str | None = None,
) -> dict[str, Any]:
    """检索标准工业设备故障代码与维修手册（alarm_code 精确优先 + 多条件 OR 相关性兜底排序）。

    Args:
        keyword: 故障现象或部件关键词，例如 电流抖动、接触器、汽蚀、轴承温度。
        alarm_code: 标准故障代码，例如 E-CURR-01、E-VIB-01。
        device_type: 设备类型，例如 电解槽、离心泵、高压电机、空压机、传送带。
    """
    get_current_gateway_context()
    manuals = _load_fault_manuals()

    code_q = alarm_code.strip().upper() if alarm_code else None
    type_q = device_type.strip() if device_type else None
    kw_q = keyword.strip().lower() if keyword else None

    # 1. 最高优先级：alarm_code 精确命中直接返回（绝不因冗余 keyword/device_type AND 过滤把精确命中过滤掉）
    if code_q:
        exact_hits = [item for item in manuals if item.get("alarm_code", "").upper() == code_q]
        if exact_hits:
            return {
                "found": True,
                "match_strategy": "exact_alarm_code",
                "count": len(exact_hits),
                "manuals": exact_hits,
            }
        # 若显式传入了未知故障码且没有其它放宽条件，直接返回未命中防止幻觉
        if not kw_q and not type_q:
            return {
                "found": False,
                "count": 0,
                "manuals": [],
                "message": f"标准故障手册中未收录故障码 {code_q}，请勿臆测。",
            }

    # 2. 多条件加权相关性检索（支持完整词 + 分词 OR 命中，按得分降序返回）
    kw_tokens = [tok for tok in _KW_SPLIT_RE.split(kw_q) if len(tok) >= 2] if kw_q else []
    scored: list[tuple[int, dict[str, Any]]] = []

    for item in manuals:
        score = 0
        haystack = json.dumps(item, ensure_ascii=False).lower()
        item_type = str(item.get("device_type") or "")

        if type_q and (type_q in item_type or item_type in type_q):
            score += 4

        if kw_q:
            if kw_q in haystack:
                score += 10
            else:
                token_hits = sum(1 for tok in kw_tokens if tok in haystack)
                if token_hits > 0:
                    score += token_hits * 3
                else:
                    # 中文短语 2-gram 软兜底（避免“轴承过热”匹配不到“轴承温度过高”）
                    cn_chars = re.findall(r"[\u4e00-\u9fff]{2,}", kw_q)
                    gram_hits = 0
                    for seg in cn_chars:
                        for i in range(len(seg) - 1):
                            if seg[i : i + 2] in haystack:
                                gram_hits += 1
                    if gram_hits >= 2:
                        score += min(6, gram_hits)

        if score > 0 and (not kw_q or score >= 4 or (not type_q and score >= 2)):
            # 若同时给了不存在的 alarm_code 且仅匹配到 device_type（未命中任何关键词），避免误返回无关手册
            if code_q and kw_q and score <= 4:
                continue
            scored.append((score, item))

    scored.sort(key=lambda pair: pair[0], reverse=True)
    matched = [item for _, item in scored[:3]]

    if not matched:
        return {
            "found": False,
            "count": 0,
            "manuals": [],
            "message": "标准故障手册中未命中相关条目，请勿臆测，建议补充现场排查信息。",
        }

    return {
        "found": True,
        "match_strategy": "ranked_or_fallback",
        "count": len(matched),
        "manuals": matched,
    }
