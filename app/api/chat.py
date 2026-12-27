"""SSE 流式诊断对话接口与异步工具执行状态查询接口。"""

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
from app.infra.redis_client import SessionLock, ShortTermSessionStore
from app.models.orm import ToolExecution
from app.models.schemas import ChatStreamRequest, UserContext

router = APIRouter(prefix="/api/v1", tags=["智能诊断对话"])


def _format_sse(event: str, payload: dict[str, object]) -> str:
    """按标准 text/event-stream 格式编码单条 SSE 推送消息。"""
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n"


@router.post("/chat/stream", summary="SSE 流式工业设备故障诊断与维修派单对话")
async def chat_stream(
    req: ChatStreamRequest,
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> StreamingResponse:
    """链路 A + B + C 主入口：JWT 鉴权 → Redis 会话分布式锁 → ReAct 流式推理 → 异步经验抽取。"""
    user = principal.user
    lock = SessionLock(f"{user.tenant_id}:{req.session_id}")
    acquired = await lock.acquire()
    if not acquired:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="当前会话正在处理上一轮请求，请稍候完成后再发送（已触发分布式防重入保护）",
        )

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
            # 前端主动中止生成时优雅退出并在 finally 释放分布式锁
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
    """按当前厂区租户隔离查询单条工具执行状态（PENDING_APPROVAL / QUEUED / RUNNING / SUCCEEDED 等）。"""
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
        "started_at": row.started_at,
        "finished_at": row.finished_at,
        "created_at": row.created_at,
    }


@router.delete("/chat/sessions/{session_id}", summary="清空指定会话的 Redis 短期上下文滑窗")
async def clear_chat_session(
    session_id: str,
    user: UserContext = Depends(get_current_user),
) -> dict[str, object]:
    """仅清理当前厂区租户下指定会话的 Redis 短期对话滑窗，不影响 Mem0 长期历史记忆。"""
    cleaned_id = session_id.strip()
    if cleaned_id:
        await ShortTermSessionStore().clear(user.tenant_id, cleaned_id)
    return {"cleared": True, "tenant_id": user.tenant_id, "session_id": cleaned_id}
