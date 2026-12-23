"""ARQ 异步任务定义：L1/L2 工具执行状态机流转、异步经验抽取与过期审批定时扫描。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from arq import ArqRedis, create_pool
from arq.connections import RedisSettings
from sqlalchemy import select

from app.config import get_settings
from app.infra.db import db_transaction, get_session_factory
from app.infra.logging_conf import bind_log_context, get_logger, reset_log_context
from app.mcp_gateway.audit import add_audit_log
from app.mcp_gateway.tools.shutdown_notify import (
    execute_dispatch_shutdown_notice,
    execute_request_spare_parts_purchase,
)
from app.mcp_gateway.tools.ticket_ops import execute_create_maintenance_ticket
from app.memory.staging_service import MemoryStagingService
from app.models.orm import ApprovalRequest, ToolExecution
from app.models.schemas import ApprovalStatus, AuditDecision, ExecutionStatus

logger = get_logger(__name__)

ARQ_QUEUE_NAME = "arq:queue:default"

_arq_pool: ArqRedis | None = None


def build_arq_redis_settings() -> RedisSettings:
    """根据平台 REDIS_URL 构造 ARQ 连接配置。"""
    settings = get_settings()
    return RedisSettings.from_dsn(settings.redis_url)


async def get_arq_pool() -> ArqRedis:
    """延迟初始化并返回进程内复用的 ARQ Redis 队列连接池。"""
    global _arq_pool
    if _arq_pool is None:
        _arq_pool = await create_pool(
            build_arq_redis_settings(),
            default_queue_name=ARQ_QUEUE_NAME,
        )
    return _arq_pool


async def close_arq_pool() -> None:
    """应用关闭时安全释放 ARQ 队列连接池。"""
    global _arq_pool
    if _arq_pool is not None:
        await _arq_pool.aclose()
        _arq_pool = None


async def enqueue_tool_execution(execution_id: str, tool_name: str, trace_id: str) -> None:
    """将待执行的 L1 写操作或已批准的 L2 高危操作投递至 ARQ 持久化队列。"""
    pool = await get_arq_pool()
    await pool.enqueue_job(
        "run_tool_execution_job",
        execution_id,
        trace_id,
        _job_id=f"exec:{execution_id}",
        _queue_name=ARQ_QUEUE_NAME,
    )
    logger.info(
        "已将异步工具任务投递至 ARQ 队列",
        extra={"extra_fields": {"execution_id": execution_id, "tool_name": tool_name}},
    )


async def enqueue_memory_extraction(
    *,
    tenant_id: str,
    user_id: str,
    session_id: str,
    trace_id: str,
    raw_text: str,
    device_code: str | None = None,
) -> None:
    """对话结束后异步投递经验四要素抽取与 PII 审查任务（不阻塞主响应）。"""
    pool = await get_arq_pool()
    await pool.enqueue_job(
        "extract_memory_candidate_job",
        tenant_id,
        user_id,
        session_id,
        trace_id,
        raw_text,
        device_code,
        _queue_name=ARQ_QUEUE_NAME,
    )
    logger.info(
        "已将对话经验抽取任务投递至 ARQ 队列",
        extra={"extra_fields": {"session_id": session_id, "device_code": device_code}},
    )


async def _dispatch_tool_executor(execution: ToolExecution) -> dict[str, Any]:
    """按注册工具名分发至具体异步执行器。"""
    kwargs = {
        "tenant_id": execution.tenant_id,
        "user_id": execution.user_id,
        "execution_id": execution.execution_id,
        "args": dict(execution.args_json or {}),
    }
    if execution.tool_name == "create_maintenance_ticket":
        return await execute_create_maintenance_ticket(**kwargs)
    if execution.tool_name == "dispatch_shutdown_notice":
        return await execute_dispatch_shutdown_notice(**kwargs)
    if execution.tool_name == "request_spare_parts_purchase":
        return await execute_request_spare_parts_purchase(**kwargs)
    raise ValueError(f"未找到工具 {execution.tool_name} 对应的异步执行器")


async def run_tool_execution_job(
    ctx: dict[str, Any],
    execution_id: str,
    trace_id: str,
) -> dict[str, Any]:
    """ARQ 任务：消费 QUEUED 状态的工具流水，驱动状态机 QUEUED → RUNNING → SUCCEEDED/FAILED。"""
    job_try = int(ctx.get("job_try") or 1)
    factory = get_session_factory()
    async with factory() as session:
        execution = await session.scalar(
            select(ToolExecution).where(ToolExecution.execution_id == execution_id)
        )
    if execution is None:
        logger.warning("ARQ 未找到对应执行流水，跳过", extra={"extra_fields": {"execution_id": execution_id}})
        return {"status": "NOT_FOUND", "execution_id": execution_id}

    tokens = bind_log_context(
        trace_id=trace_id or execution.trace_id,
        tenant_id=execution.tenant_id,
        user_id=execution.user_id,
    )
    try:
        # 终态幂等保护：已完成/已拒绝/已过期绝不重复执行
        if execution.status in {
            ExecutionStatus.SUCCEEDED.value,
            ExecutionStatus.REJECTED.value,
            ExecutionStatus.EXPIRED.value,
        }:
            logger.info(
                "执行流水已处于终态，跳过重复消费",
                extra={"extra_fields": {"execution_id": execution_id, "status": execution.status}},
            )
            return {
                "status": execution.status,
                "execution_id": execution_id,
                "result": execution.result_json,
            }

        # 安全防线：处于 PENDING_APPROVAL 的 L2 高危任务绝不能在未经批准时偷跑
        if execution.status == ExecutionStatus.PENDING_APPROVAL.value:
            logger.warning(
                "拦截到未获批准的 L2 高危任务消费请求",
                extra={"extra_fields": {"execution_id": execution_id}},
            )
            return {"status": ExecutionStatus.PENDING_APPROVAL.value, "execution_id": execution_id}

        # 1. 状态流转：QUEUED/FAILED -> RUNNING
        async with db_transaction() as session:
            db_exec = await session.scalar(
                select(ToolExecution).where(ToolExecution.execution_id == execution_id)
            )
            if db_exec is None:
                return {"status": "NOT_FOUND", "execution_id": execution_id}
            db_exec.status = ExecutionStatus.RUNNING.value
            db_exec.started_at = datetime.now()
            db_exec.retry_count = max(0, job_try - 1)
            execution = db_exec

        # 2. 执行具体工业运维写操作
        try:
            result_payload = await _dispatch_tool_executor(execution)
        except Exception as exc:
            async with db_transaction() as session:
                db_exec = await session.scalar(
                    select(ToolExecution).where(ToolExecution.execution_id == execution_id)
                )
                if db_exec is not None:
                    db_exec.status = ExecutionStatus.FAILED.value
                    db_exec.error_message = str(exc)[:2000]
                    db_exec.finished_at = datetime.now()
                    add_audit_log(
                        session,
                        trace_id=trace_id or db_exec.trace_id,
                        tenant_id=db_exec.tenant_id,
                        user_id=db_exec.user_id,
                        action_type="TOOL_EXEC_FAIL",
                        target=db_exec.tool_name,
                        decision=AuditDecision.DENY,
                        detail_json={"execution_id": execution_id, "error": str(exc)},
                    )
            logger.error(
                "ARQ 异步工具执行失败",
                extra={"extra_fields": {"execution_id": execution_id, "error": str(exc)}},
            )
            raise

        # 3. 状态流转：RUNNING -> SUCCEEDED + 审计落库
        async with db_transaction() as session:
            db_exec = await session.scalar(
                select(ToolExecution).where(ToolExecution.execution_id == execution_id)
            )
            if db_exec is not None:
                db_exec.status = ExecutionStatus.SUCCEEDED.value
                db_exec.result_json = result_payload
                db_exec.error_message = None
                db_exec.finished_at = datetime.now()
                add_audit_log(
                    session,
                    trace_id=trace_id or db_exec.trace_id,
                    tenant_id=db_exec.tenant_id,
                    user_id=db_exec.user_id,
                    action_type="TOOL_EXEC_DONE",
                    target=db_exec.tool_name,
                    decision=AuditDecision.ALLOW,
                    detail_json={"execution_id": execution_id, "result": result_payload},
                )

        logger.info(
            "ARQ 异步工具执行成功",
            extra={"extra_fields": {"execution_id": execution_id, "tool_name": execution.tool_name}},
        )
        return {
            "status": ExecutionStatus.SUCCEEDED.value,
            "execution_id": execution_id,
            "result": result_payload,
        }
    finally:
        reset_log_context(tokens)


async def extract_memory_candidate_job(
    ctx: dict[str, Any],
    tenant_id: str,
    user_id: str,
    session_id: str,
    trace_id: str,
    raw_text: str,
    device_code: str | None = None,
    use_llm: bool = True,
) -> dict[str, Any]:
    """ARQ 任务：对话后异步抽取四要素候选记忆并经 PII 闸门落库暂存表。"""
    _ = ctx
    tokens = bind_log_context(trace_id=trace_id, tenant_id=tenant_id, user_id=user_id)
    try:
        service = MemoryStagingService()
        candidate = await service.stage_from_text(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            trace_id=trace_id,
            raw_text=raw_text,
            device_code=device_code,
            use_llm=use_llm,
        )
        if candidate is None:
            return {"staged": False}
        return {
            "staged": True,
            "candidate_id": candidate.candidate_id,
            "status": candidate.status,
            "pii_flagged": bool(candidate.pii_flagged),
        }
    finally:
        reset_log_context(tokens)


async def expire_pending_approvals_job(ctx: dict[str, Any]) -> dict[str, Any]:
    """ARQ 定时任务（每分钟）：扫描已超时的 PENDING 审批单并联动置为 EXPIRED。"""
    _ = ctx
    now = datetime.now()
    expired_ids: list[str] = []

    async with db_transaction() as session:
        overdue_list = (
            (
                await session.execute(
                    select(ApprovalRequest).where(
                        ApprovalRequest.status == ApprovalStatus.PENDING.value,
                        ApprovalRequest.expires_at < now,
                    )
                )
            )
            .scalars()
            .all()
        )
        for appr in overdue_list:
            appr.status = ApprovalStatus.EXPIRED.value
            appr.decided_at = now
            appr.decision_note = "超过审批有效期，系统定时任务自动关闭"
            expired_ids.append(appr.approval_id)

            exec_row = await session.scalar(
                select(ToolExecution).where(ToolExecution.execution_id == appr.execution_id)
            )
            trace_id = exec_row.trace_id if exec_row is not None else f"tr-exp-{appr.approval_id}"
            if exec_row is not None and exec_row.status == ExecutionStatus.PENDING_APPROVAL.value:
                exec_row.status = ExecutionStatus.EXPIRED.value
                exec_row.finished_at = now

            add_audit_log(
                session,
                trace_id=trace_id,
                tenant_id=appr.tenant_id,
                user_id="system_cron",
                action_type="APPROVAL_EXPIRE",
                target=appr.tool_name,
                decision=AuditDecision.DENY,
                detail_json={
                    "approval_id": appr.approval_id,
                    "execution_id": appr.execution_id,
                    "reason": "高危审批单超时过期",
                },
            )

    if expired_ids:
        logger.info(
            "定时清理过期高危审批单完成",
            extra={"extra_fields": {"expired_count": len(expired_ids), "approval_ids": expired_ids}},
        )
    return {"expired_count": len(expired_ids), "approval_ids": expired_ids}
