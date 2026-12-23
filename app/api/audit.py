"""不可变安全审计日志查询与全链路 trace_id 回放接口。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy import asc, desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import db_session_dep, get_current_user
from app.models.orm import AuditLog
from app.models.schemas import AuditDecision, AuditLogOut, UserContext, UserRole

router = APIRouter(prefix="/api/v1/audit", tags=["安全审计回放"])


@router.get("", response_model=list[AuditLogOut], summary="按 trace_id 回放或筛选安全审计日志")
async def query_audit_logs(
    trace_id: str | None = Query(default=None, description="指定全链路 trace_id 按时间正序回放"),
    action_type: str | None = Query(default=None, description="动作类型过滤，如 TOOL_CALL / POLICY_DENY / APPROVAL"),
    decision: AuditDecision | None = Query(default=None, description="策略决策过滤：ALLOW / DENY / REQUIRE_APPROVAL"),
    limit: int = Query(default=50, ge=1, le=200),
    user: UserContext = Depends(get_current_user),
    session: AsyncSession = Depends(db_session_dep),
) -> list[AuditLogOut]:
    """严格按当前厂区租户隔离查询不可变审计表；主管看全厂区，普通成员仅看本人操作轨迹。"""
    stmt = select(AuditLog).where(AuditLog.tenant_id == user.tenant_id)
    if user.role != UserRole.ADMIN:
        stmt = stmt.where(AuditLog.user_id == user.user_id)
    if trace_id:
        stmt = stmt.where(AuditLog.trace_id == trace_id.strip())
    if action_type:
        stmt = stmt.where(AuditLog.action_type == action_type.strip())
    if decision is not None:
        stmt = stmt.where(AuditLog.decision == decision.value)

    # 指定 trace_id 时按时间正序便于完整链路回放，否则按最新倒序展示
    stmt = stmt.order_by(asc(AuditLog.id) if trace_id else desc(AuditLog.id)).limit(limit)
    rows = (await session.execute(stmt)).scalars().all()
    return [AuditLogOut.model_validate(r) for r in rows]
