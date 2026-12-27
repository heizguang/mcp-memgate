"""持久化记忆治理接口：口语经验暂存、候选审核确认入 Mem0、拒绝、撤销与隔离检索。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import desc, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import db_session_dep, get_current_user
from app.memory.mem0_adapter import get_mem0_adapter
from app.memory.staging_service import MemoryStagingService
from app.models.orm import MemoryCandidate
from app.models.schemas import MemoryCandidateOut, MemoryStatus, UserContext, UserRole

router = APIRouter(prefix="/api/v1/memories", tags=["持久化记忆治理"])


class StageMemoryRequest(BaseModel):
    """手动提交现场口语维修经验进入四要素抽取与 PII 审查请求体。"""

    raw_text: str = Field(..., min_length=4, max_length=2000, description="口语化现场维修反馈文本")
    session_id: str = Field(default="manual-stage", max_length=64, description="关联会话ID")
    device_code: str | None = Field(default=None, max_length=64, description="可选关联设备编号")
    use_llm: bool = Field(default=True, description="是否调用轻量模型抽取四要素（失败自动降级规则抽取）")


@router.get(
    "/candidates",
    response_model=list[MemoryCandidateOut],
    summary="查询当前厂区用户的候选记忆暂存列表",
)
async def list_candidates(
    mem_status: MemoryStatus | None = Query(default=None, alias="status", description="按审核状态过滤"),
    device_code: str | None = Query(default=None, description="按设备编号过滤"),
    limit: int = Query(default=50, ge=1, le=200),
    user: UserContext = Depends(get_current_user),
    session: AsyncSession = Depends(db_session_dep),
) -> list[MemoryCandidateOut]:
    """按厂区租户隔离返回候选记忆：主管看全厂区全部记录；工程师/巡检员可见全厂区已确认共享经验 + 本人提交记录。"""
    stmt = select(MemoryCandidate).where(MemoryCandidate.tenant_id == user.tenant_id)
    if user.role != UserRole.ADMIN:
        stmt = stmt.where(
            or_(
                MemoryCandidate.user_id == user.user_id,
                MemoryCandidate.status == MemoryStatus.CONFIRMED.value,
            )
        )
    if mem_status is not None:
        stmt = stmt.where(MemoryCandidate.status == mem_status.value)
    if device_code:
        stmt = stmt.where(MemoryCandidate.device_code == device_code.strip().upper())
    stmt = stmt.order_by(desc(MemoryCandidate.created_at)).limit(limit)
    rows = (await session.execute(stmt)).scalars().all()
    return [MemoryCandidateOut.model_validate(r) for r in rows]


@router.post("/stage", summary="提交现场口语经验执行四要素抽取与 PII 审查入暂存区")
async def stage_memory(
    req: StageMemoryRequest,
    user: UserContext = Depends(get_current_user),
) -> dict[str, object]:
    """实时触发四要素抽取 + PII/密钥正则闸门，落库 `memory_candidates` 等待人工确认（viewer 只读禁止提交）。"""
    if user.role == UserRole.VIEWER:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="权限不足：只读巡检员（viewer）仅可检索共享经验，不可提交写入记忆",
        )
    service = MemoryStagingService()
    candidate = await service.stage_from_text(
        tenant_id=user.tenant_id,
        user_id=user.user_id,
        session_id=req.session_id,
        trace_id=user.trace_id,
        raw_text=req.raw_text,
        device_code=req.device_code,
        use_llm=req.use_llm,
    )
    if candidate is None:
        return {
            "staged": False,
            "message": "未从文本中识别出有价值的工业设备维修经验，已忽略入库",
        }
    return {
        "staged": True,
        "candidate": MemoryCandidateOut.model_validate(candidate),
        "message": (
            "命中敏感信息或密钥规则，已拦截并标记为 BLOCKED_PII"
            if candidate.pii_flagged
            else "已抽取为四要素标准化候选记忆并落库暂存，请人工确认后写入 Mem0"
        ),
    }


@router.post(
    "/candidates/{candidate_id}/confirm",
    response_model=MemoryCandidateOut,
    summary="人工确认候选记忆并精准写入 Mem0（infer=False）",
)
async def confirm_candidate(
    candidate_id: str,
    user: UserContext = Depends(get_current_user),
) -> MemoryCandidateOut:
    """将 PENDING 状态且无敏感风险的候选记忆写入 Mem0 + Qdrant，写入不可变审计日志。"""
    service = MemoryStagingService()
    try:
        updated = await service.confirm_candidate(
            tenant_id=user.tenant_id,
            operator_user_id=user.user_id,
            operator_role=user.role,
            candidate_id=candidate_id,
            trace_id=user.trace_id,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return MemoryCandidateOut.model_validate(updated)


@router.post(
    "/candidates/{candidate_id}/reject",
    response_model=MemoryCandidateOut,
    summary="人工拒绝候选记忆（不写入向量库）",
)
async def reject_candidate(
    candidate_id: str,
    user: UserContext = Depends(get_current_user),
) -> MemoryCandidateOut:
    """将待审候选记忆标记为 REJECTED。"""
    service = MemoryStagingService()
    try:
        updated = await service.reject_candidate(
            tenant_id=user.tenant_id,
            operator_user_id=user.user_id,
            operator_role=user.role,
            candidate_id=candidate_id,
            trace_id=user.trace_id,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return MemoryCandidateOut.model_validate(updated)


@router.delete("/candidates/{candidate_id}", summary="删除候选记忆并同步撤销 Mem0 向量条目")
async def delete_candidate(
    candidate_id: str,
    user: UserContext = Depends(get_current_user),
) -> dict[str, object]:
    """删除暂存表记录，若已写入 Mem0 则联动从 Qdrant 移除。"""
    service = MemoryStagingService()
    try:
        await service.delete_candidate_and_memory(
            tenant_id=user.tenant_id,
            operator_user_id=user.user_id,
            operator_role=user.role,
            candidate_id=candidate_id,
            trace_id=user.trace_id,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    return {"deleted": True, "candidate_id": candidate_id, "message": "已删除该记忆记录"}


@router.get("/search", summary="按当前厂区租户与用户语义检索 Mem0 长期经验")
async def search_memories(
    q: str = Query(..., min_length=1, max_length=500, description="检索查询语句"),
    device_code: str | None = Query(default=None, description="可选设备编号过滤"),
    top_k: int = Query(default=5, ge=1, le=20),
    threshold: float | None = Query(default=None, ge=0.0, le=1.0),
    user: UserContext = Depends(get_current_user),
) -> dict[str, object]:
    """实时检索当前租户和用户在 Mem0 中已确认的长期维修经验。"""
    adapter = get_mem0_adapter()
    hits = await adapter.search_memories(
        tenant_id=user.tenant_id,
        user_id=user.user_id,
        query=q,
        device_code=device_code,
        top_k=top_k,
        threshold=threshold,
    )
    return {
        "tenant_id": user.tenant_id,
        "user_id": user.user_id,
        "device_code": device_code.strip().upper() if device_code else None,
        "count": len(hits),
        "results": hits,
    }
