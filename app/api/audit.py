"""不可变安全审计日志查询、权威动作枚举字典与全链路 trace_id 回放接口。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import asc, desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import db_session_dep, get_current_user
from app.models.orm import AuditLog
from app.models.schemas import AuditDecision, AuditLogOut, UserContext, UserRole

router = APIRouter(prefix="/api/v1/audit", tags=["安全审计回放"])

# 后端权威审计动作类型枚举（与全部模块写入的 action_type 严格对齐，前端动态拉取杜绝枚举漂移）
AUDIT_ACTION_TYPES: list[dict[str, str]] = [
    {"value": "CHAT_COMPLETE", "label": "CHAT_COMPLETE（对话闭环完成）"},
    {"value": "TOOL_CALL", "label": "TOOL_CALL（MCP 工具调用）"},
    {"value": "TOOL_EXEC_DONE", "label": "TOOL_EXEC_DONE（异步执行成功）"},
    {"value": "TOOL_EXEC_FAIL", "label": "TOOL_EXEC_FAIL（异步执行失败）"},
    {"value": "POLICY_DENY", "label": "POLICY_DENY（策略/RBAC/限流拦截）"},
    {"value": "APPROVAL", "label": "APPROVAL（主管审批决策）"},
    {"value": "APPROVAL_RENEW", "label": "APPROVAL_RENEW（审批续期/催办）"},
    {"value": "APPROVAL_EXPIRE", "label": "APPROVAL_EXPIRE（审批超时关闭）"},
    {"value": "MEMORY_RECALL", "label": "MEMORY_RECALL（Mem0 跨会话召回）"},
    {"value": "MEMORY_STAGE", "label": "MEMORY_STAGE（记忆暂存落库）"},
    {"value": "MEMORY_COMMIT", "label": "MEMORY_COMMIT（人工确认入 Mem0）"},
    {"value": "MEMORY_REJECT", "label": "MEMORY_REJECT（人工拒绝候选记忆）"},
    {"value": "MEMORY_DELETE", "label": "MEMORY_DELETE（删除与向量撤销）"},
    {"value": "MEMORY_BLOCK_PII", "label": "MEMORY_BLOCK_PII（PII/密钥闸门拦截）"},
]


@router.get("/meta", summary="获取审计动作类型与决策枚举字典（前后端单一真相源）")
async def get_audit_meta(
    _: UserContext = Depends(get_current_user),
) -> dict[str, object]:
    """下发权威审计枚举供前端下拉框动态渲染，杜绝硬编码漂移。"""
    return {
        "action_types": AUDIT_ACTION_TYPES,
        "decisions": [
            {"value": AuditDecision.ALLOW.value, "label": "ALLOW（放行）"},
            {"value": AuditDecision.REQUIRE_APPROVAL.value, "label": "REQUIRE_APPROVAL（挂起待批）"},
            {"value": AuditDecision.DENY.value, "label": "DENY（拦截拒绝）"},
        ],
    }


@router.get("", response_model=list[AuditLogOut], summary="按 trace_id 回放或筛选安全审计日志")
async def query_audit_logs(
    trace_id: str | None = Query(default=None, description="指定全链路 trace_id 按时间正序回放"),
    action_type: str | None = Query(default=None, description="动作类型过滤，如 TOOL_CALL / MEMORY_BLOCK_PII"),
    target: str | None = Query(default=None, max_length=128, description="按目标对象（工具名或接口）模糊筛选"),
    decision: AuditDecision | None = Query(default=None, description="策略决策过滤：ALLOW / DENY / REQUIRE_APPROVAL"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=10000, description="分页偏移量"),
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
        normalized_action = action_type.strip().upper()
        valid_actions = {item["value"] for item in AUDIT_ACTION_TYPES}
        if normalized_action not in valid_actions:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"非法审计动作类型 '{action_type}'，合法可选值：{sorted(valid_actions)}",
            )
        stmt = stmt.where(AuditLog.action_type == normalized_action)
    if target and target.strip():
        stmt = stmt.where(AuditLog.target.contains(target.strip()))
    if decision is not None:
        stmt = stmt.where(AuditLog.decision == decision.value)

    # 指定 trace_id 时按时间正序便于完整链路回放，否则按最新倒序展示
    stmt = (
        stmt.order_by(asc(AuditLog.id) if trace_id else desc(AuditLog.id))
        .offset(offset)
        .limit(limit)
    )
    rows = (await session.execute(stmt)).scalars().all()
    return [AuditLogOut.model_validate(r) for r in rows]
