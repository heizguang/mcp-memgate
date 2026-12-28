"""高危操作人工审批接口（Human-in-the-Loop）：列表查询、车间主管批准/拒绝与恢复异步执行。"""

from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import db_session_dep, get_current_user, require_admin
from app.config import get_settings
from app.infra.db import db_transaction
from app.infra.logging_conf import get_logger
from app.infra.redis_client import ShortTermSessionStore
from app.infra.time_utils import now_shanghai_naive, to_iso_shanghai
from app.mcp_gateway.audit import add_audit_log
from app.models.orm import ApprovalRequest, ToolExecution
from app.models.schemas import (
    ApprovalDecisionRequest,
    ApprovalRequestOut,
    ApprovalStatus,
    AuditDecision,
    ExecutionStatus,
    UserContext,
    UserRole,
)
from app.workers.tasks import enqueue_tool_execution

logger = get_logger(__name__)
router = APIRouter(prefix="/api/v1/approvals", tags=["高危审批流"])


@router.get("", response_model=list[ApprovalRequestOut], summary="查询当前厂区的高危审批单列表")
async def list_approvals(
    approval_status: ApprovalStatus | None = Query(default=None, alias="status", description="按状态过滤"),
    limit: int = Query(default=30, ge=1, le=100, description="返回数量上限"),
    user: UserContext = Depends(get_current_user),
    session: AsyncSession = Depends(db_session_dep),
) -> list[ApprovalRequestOut]:
    """按租户隔离返回审批单：车间主管查看全厂区，普通工程师仅查看本人发起的审批单。"""
    stmt = select(ApprovalRequest).where(ApprovalRequest.tenant_id == user.tenant_id)
    if user.role != UserRole.ADMIN:
        stmt = stmt.where(ApprovalRequest.requester_id == user.user_id)
    if approval_status is not None:
        stmt = stmt.where(ApprovalRequest.status == approval_status.value)
    stmt = stmt.order_by(desc(ApprovalRequest.created_at)).limit(limit)
    rows = (await session.execute(stmt)).scalars().all()
    return [ApprovalRequestOut.model_validate(r) for r in rows]


@router.post("/{approval_id}/decision", summary="车间主管审批高危操作（批准后自动投递 ARQ 恢复执行）")
async def decide_approval(
    approval_id: str,
    req: ApprovalDecisionRequest,
    admin: UserContext = Depends(require_admin),
) -> dict[str, object]:
    """在数据库行锁事务内原子校验有效期与状态机，批准后投递 ARQ 异步恢复执行。"""
    now = now_shanghai_naive()
    should_enqueue = False
    execution_id = ""
    tool_name = ""
    session_id = ""
    requester_id = ""
    original_trace_id = admin.trace_id
    out_status = ""
    exec_status = ""
    deferred_error: HTTPException | None = None

    async with db_transaction() as session:
        appr = await session.scalar(
            select(ApprovalRequest)
            .where(
                ApprovalRequest.approval_id == approval_id,
                ApprovalRequest.tenant_id == admin.tenant_id,
            )
            .with_for_update()
        )
        if appr is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"未找到审批单 {approval_id}（或不属于当前厂区租户）",
            )
        if appr.status != ApprovalStatus.PENDING.value:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"审批单当前状态为 {appr.status}，无法重复审批",
            )

        # 职责分离（SoD）防线：禁止管理员自批自审本人发起的高危单（允许本人撤回/拒绝）
        # 注意：需先正常提交事务再在事务外抛出 403，避免 db_transaction() 回滚审计记录
        if (
            req.decision == "approve"
            and get_settings().approval_disallow_self_approve
            and appr.requester_id == admin.user_id
        ):
            add_audit_log(
                session,
                trace_id=admin.trace_id,
                tenant_id=admin.tenant_id,
                user_id=admin.user_id,
                action_type="POLICY_DENY",
                target=appr.tool_name,
                decision=AuditDecision.DENY,
                detail_json={
                    "approval_id": approval_id,
                    "requester_id": appr.requester_id,
                    "reason": "触发职责分离(SoD)校验：禁止管理员自批自审本人发起的高危操作",
                },
            )
            await session.flush()
            deferred_error = HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="职责分离（SoD）拦截：禁止管理员自批自审本人发起的高危审批单，请由其他主管复核或选择拒绝",
            )
        else:
            exec_row = await session.scalar(
                select(ToolExecution)
                .where(ToolExecution.execution_id == appr.execution_id)
                .with_for_update()
            )
            if exec_row is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"未找到关联执行流水 {appr.execution_id}",
                )

            execution_id = exec_row.execution_id
            tool_name = exec_row.tool_name
            session_id = exec_row.session_id
            requester_id = appr.requester_id
            original_trace_id = exec_row.trace_id

            # 过期校验：若已超审批有效期，原子标 EXPIRED 并提交事务后再抛 409，避免状态回滚
            if appr.expires_at < now:
                appr.status = ApprovalStatus.EXPIRED.value
                appr.decided_at = now
                appr.decision_note = "审批时已超过有效期，系统拒绝恢复执行"
                exec_row.status = ExecutionStatus.EXPIRED.value
                exec_row.finished_at = now
                add_audit_log(
                    session,
                    trace_id=admin.trace_id,
                    tenant_id=admin.tenant_id,
                    user_id=admin.user_id,
                    action_type="APPROVAL",
                    target=tool_name,
                    decision=AuditDecision.DENY,
                    detail_json={
                        "approval_id": approval_id,
                        "execution_id": execution_id,
                        "reason": "审批单已过期",
                    },
                )
                await session.flush()
                deferred_error = HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="该高危审批单已过期，无法批准执行，请重新发起申请",
                )
            else:
                appr.approver_id = admin.user_id
                appr.decided_at = now
                appr.decision_note = req.note

                if req.decision == "approve":
                    appr.status = ApprovalStatus.APPROVED.value
                    exec_row.status = ExecutionStatus.QUEUED.value
                    should_enqueue = True
                    add_audit_log(
                        session,
                        trace_id=admin.trace_id,
                        tenant_id=admin.tenant_id,
                        user_id=admin.user_id,
                        action_type="APPROVAL",
                        target=tool_name,
                        decision=AuditDecision.ALLOW,
                        detail_json={
                            "approval_id": approval_id,
                            "execution_id": execution_id,
                            "decision": "APPROVED",
                            "note": req.note,
                        },
                    )
                else:
                    appr.status = ApprovalStatus.REJECTED.value
                    exec_row.status = ExecutionStatus.REJECTED.value
                    exec_row.finished_at = now
                    add_audit_log(
                        session,
                        trace_id=admin.trace_id,
                        tenant_id=admin.tenant_id,
                        user_id=admin.user_id,
                        action_type="APPROVAL",
                        target=tool_name,
                        decision=AuditDecision.DENY,
                        detail_json={
                            "approval_id": approval_id,
                            "execution_id": execution_id,
                            "decision": "REJECTED",
                            "note": req.note,
                        },
                    )
                await session.flush()
                out_status = appr.status
                exec_status = exec_row.status

    if deferred_error is not None:
        raise deferred_error

    enqueued = False
    if should_enqueue:
        await enqueue_tool_execution(execution_id, tool_name, original_trace_id)
        enqueued = True

    # 向原会话短期滑窗追加审批结果通知，便于后续对话无缝恢复上下文
    try:
        store = ShortTermSessionStore()
        notice = (
            f"【高危审批通知】审批单 {approval_id}（工具 {tool_name}）已由车间主管 {admin.username} "
            f"{'批准并投递异步恢复执行' if should_enqueue else '拒绝'}。"
            + (f" 备注：{req.note}" if req.note else "")
        )
        await store.append_messages(
            admin.tenant_id,
            f"{requester_id}:{session_id}" if requester_id else session_id,
            [{"role": "assistant", "content": notice}],
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("写入会话审批恢复通知失败", extra={"extra_fields": {"error": str(exc)}})

    return {
        "approval_id": approval_id,
        "execution_id": execution_id,
        "tool_name": tool_name,
        "approval_status": out_status,
        "execution_status": exec_status,
        "enqueued": enqueued,
        "message": "已批准该高危操作并投递至 ARQ 队列恢复执行" if should_enqueue else "已拒绝该高危操作申请",
    }


@router.post("/{approval_id}/renew", summary="高危审批单续期/催办（延长有效期 2 小时）")
async def renew_approval(
    approval_id: str,
    user: UserContext = Depends(get_current_user),
) -> dict[str, object]:
    """允许原申请人或车间主管为尚未超时的 PENDING 审批单续期 2 小时，防止现场忙碌误过期。"""
    now = now_shanghai_naive()
    async with db_transaction() as session:
        appr = await session.scalar(
            select(ApprovalRequest)
            .where(
                ApprovalRequest.approval_id == approval_id,
                ApprovalRequest.tenant_id == user.tenant_id,
            )
            .with_for_update()
        )
        if appr is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"未找到审批单 {approval_id}（或不属于当前厂区租户）",
            )
        if user.role != UserRole.ADMIN and appr.requester_id != user.user_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="权限不足：仅原申请人或车间主管可续期审批单",
            )
        if appr.status != ApprovalStatus.PENDING.value:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"审批单当前状态为 {appr.status}，无法续期",
            )
        new_expiry = max(now, appr.expires_at) + timedelta(hours=2)
        appr.expires_at = new_expiry
        add_audit_log(
            session,
            trace_id=user.trace_id,
            tenant_id=user.tenant_id,
            user_id=user.user_id,
            action_type="APPROVAL_RENEW",
            target=appr.tool_name,
            decision=AuditDecision.ALLOW,
            detail_json={"approval_id": approval_id, "new_expires_at": to_iso_shanghai(new_expiry)},
        )
        await session.flush()

    return {
        "approval_id": approval_id,
        "expires_at": to_iso_shanghai(new_expiry),
        "message": "已成功续期 2 小时并记录催办审计日志",
    }
