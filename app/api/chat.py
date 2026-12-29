"""SSE 流式诊断对话接口、短期会话清理与异步工具执行状态查询接口。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.loop import IndustrialAgentLoop
from app.api.deps import (
    AuthenticatedPrincipal,
    db_session_dep,
    get_current_principal,
    get_current_user,
)
from app.config import get_settings
from app.infra.logging_conf import get_logger
from app.infra.redis_client import SessionLock, ShortTermSessionStore, SlidingWindowRateLimiter
from app.infra.time_utils import to_iso_shanghai
from app.models.orm import ToolExecution
from app.models.schemas import ChatStreamRequest, UserContext, UserRole

logger = get_logger(__name__)
router = APIRouter(prefix="/api/v1", tags=["智能诊断对话"])


def _format_sse(event: str, payload: dict[str, object]) -> str:
    """按标准 text/event-stream 格式编码单条 SSE 推送消息。"""
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n"


@router.post("/chat/stream", summary="SSE 流式工业设备故障诊断与维修派单对话")
async def chat_stream(
    req: ChatStreamRequest,
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> StreamingResponse:
    """链路 A + B + C 主入口：JWT 鉴权 → 对话限流 → Redis 会话分布式锁 → ReAct 流式推理 → 异步经验抽取。"""
    user = principal.user
    settings = get_settings()

    # 单用户分钟级对话接口限流保护
    try:
        allowed, _ = await SlidingWindowRateLimiter().check_and_record(
            tenant_id=user.tenant_id,
            user_id=user.user_id,
            tool_name="chat_stream",
            limit_per_min=settings.chat_rate_limit_per_min,
        )
        if not allowed:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"对话请求过于频繁（上限 {settings.chat_rate_limit_per_min} 次/分钟），请稍后再试",
            )
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("对话限流检查降级放行", extra={"extra_fields": {"error": str(exc)}})

    lock = SessionLock(f"{user.tenant_id}:{req.session_id}")
    acquired = await lock.acquire()
    if not acquired:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="当前会话正在处理上一轮请求，请稍候完成后再发送（已触发分布式防重入保护）",
        )
    # 启动 Lua 看门狗自动续期，防止多轮 ReAct 流式推理超过默认 TTL 导致锁提前失效
    lock.start_watchdog()

    loop = IndustrialAgentLoop()

    async def _event_generator() -> AsyncIterator[str]:
        try:
            async for ev in loop.run_stream(
                user=user,
                access_token=principal.access_token,
                session_id=req.session_id,
                user_message=req.message,
                device_code=req.device_code,
            ):
                yield _format_sse(
                    ev.event,
                    {
                        "event": ev.event,
                        "trace_id": ev.trace_id,
                        "data": ev.data,
                    },
                )
        except asyncio.CancelledError:
            return
        finally:
            await lock.release()

    return StreamingResponse(
        _event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
            "X-Trace-Id": user.trace_id,
        },
    )


@router.get("/executions/{execution_id}", summary="查询异步工具执行状态机与结果回执")
async def get_execution_status(
    execution_id: str,
    user: UserContext = Depends(get_current_user),
    session: AsyncSession = Depends(db_session_dep),
) -> dict[str, object]:
    """按厂区租户及最小权限隔离查询单条工具执行状态（普通成员仅可查看本人执行流水，主管看全厂区）。"""
    row = await session.scalar(
        select(ToolExecution).where(
            ToolExecution.execution_id == execution_id,
            ToolExecution.tenant_id == user.tenant_id,
        )
    )
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"未找到执行流水 {execution_id}（或不属于当前厂区租户）",
        )
    if user.role != UserRole.ADMIN and row.user_id != user.user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="权限不足：仅可查看本人发起的工具执行流水或由车间主管查看",
        )
    return {
        "execution_id": row.execution_id,
        "trace_id": row.trace_id,
        "tenant_id": row.tenant_id,
        "user_id": row.user_id,
        "session_id": row.session_id,
        "tool_name": row.tool_name,
        "status": row.status,
        "args": row.args_json,
        "result": row.result_json,
        "error_message": row.error_message,
        "retry_count": row.retry_count,
        "started_at": to_iso_shanghai(row.started_at),
        "finished_at": to_iso_shanghai(row.finished_at),
        "created_at": to_iso_shanghai(row.created_at),
    }


@router.delete("/chat/sessions/{session_id}", summary="清空当前用户指定会话的 Redis 短期上下文滑窗")
async def clear_chat_session(
    session_id: str,
    user: UserContext = Depends(get_current_user),
) -> dict[str, object]:
    """严格校验会话归属权（同租户他人尝试删除直接返回 403 Forbidden），再清理本人短期滑窗。"""
    cleaned_id = session_id.strip()
    if cleaned_id:
        store = ShortTermSessionStore()
        owner = await store.get_owner(user.tenant_id, cleaned_id)
        if owner is not None and owner != user.user_id and user.role != UserRole.ADMIN:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="权限不足：禁止删除其他用户的对话会话",
            )
        target_uid = owner or user.user_id
        await store.clear(user.tenant_id, f"{target_uid}:{cleaned_id}")
        await store.clear_owner(user.tenant_id, cleaned_id)
    return {"cleared": True, "tenant_id": user.tenant_id, "session_id": cleaned_id}
