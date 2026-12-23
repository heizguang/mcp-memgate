"""不可变安全审计日志写入服务（仅追加，不修改）。"""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.infra.db import db_transaction
from app.infra.security import sanitize_args_for_audit
from app.models.orm import AuditLog
from app.models.schemas import AuditDecision


def build_audit_log(
    *,
    trace_id: str,
    tenant_id: str,
    user_id: str,
    action_type: str,
    target: str,
    decision: AuditDecision | str,
    detail_json: dict[str, Any] | None = None,
    latency_ms: int = 0,
) -> AuditLog:
    """构造待追加的不可变审计日志实体，并对详情字段执行敏感信息脱敏。"""
    decision_val = decision.value if isinstance(decision, AuditDecision) else str(decision)
    safe_detail = sanitize_args_for_audit(detail_json) if detail_json is not None else None
    return AuditLog(
        trace_id=trace_id,
        tenant_id=tenant_id,
        user_id=user_id,
        action_type=action_type,
        target=target,
        decision=decision_val,
        detail_json=safe_detail,
        latency_ms=max(0, int(latency_ms)),
    )


def add_audit_log(
    session: AsyncSession,
    *,
    trace_id: str,
    tenant_id: str,
    user_id: str,
    action_type: str,
    target: str,
    decision: AuditDecision | str,
    detail_json: dict[str, Any] | None = None,
    latency_ms: int = 0,
) -> AuditLog:
    """在当前数据库事务内追加一条审计日志。"""
    entry = build_audit_log(
        trace_id=trace_id,
        tenant_id=tenant_id,
        user_id=user_id,
        action_type=action_type,
        target=target,
        decision=decision,
        detail_json=detail_json,
        latency_ms=latency_ms,
    )
    session.add(entry)
    return entry


async def write_audit_standalone(
    *,
    trace_id: str,
    tenant_id: str,
    user_id: str,
    action_type: str,
    target: str,
    decision: AuditDecision | str,
    detail_json: dict[str, Any] | None = None,
    latency_ms: int = 0,
) -> None:
    """独立事务写入一条审计日志，确保被拒绝或异常拦截的调用也 100% 落库留痕。"""
    async with db_transaction() as session:
        add_audit_log(
            session,
            trace_id=trace_id,
            tenant_id=tenant_id,
            user_id=user_id,
            action_type=action_type,
            target=target,
            decision=decision,
            detail_json=detail_json,
            latency_ms=latency_ms,
        )
