"""FastAPI 通用依赖注入：Bearer JWT 鉴权、租户上下文注入、角色守卫与异步数据库会话。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.infra.db import get_db_session
from app.infra.logging_conf import (
    bind_log_context,
    generate_trace_id,
    reset_log_context,
    trace_id_var,
)
from app.infra.security import AuthError, decode_access_token
from app.models.schemas import UserContext, UserRole

_bearer_scheme = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class AuthenticatedPrincipal:
    """包含经校验 UserContext 与原始 JWT（用于向 FastMCP 网关安全透传）。"""

    user: UserContext
    access_token: str


async def get_current_principal(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
) -> AsyncIterator[AuthenticatedPrincipal]:
    """解析并校验 Authorization Bearer JWT，向当前请求日志上下文注入 tenant_id 与 user_id。"""
    if credentials is None or not credentials.credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="缺少认证令牌，请先登录获取 Bearer JWT",
        )
    token = credentials.credentials.strip()
    try:
        claims = decode_access_token(token)
    except AuthError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(exc),
        ) from exc

    current_trace = trace_id_var.get()
    if not current_trace or current_trace == "-":
        current_trace = request.headers.get("X-Trace-Id") or generate_trace_id()

    user_ctx = UserContext(
        tenant_id=claims["tenant_id"],
        user_id=claims["user_id"],
        username=claims["username"],
        role=claims["role"],
        trace_id=current_trace,
    )
    tokens = bind_log_context(
        trace_id=current_trace,
        tenant_id=user_ctx.tenant_id,
        user_id=user_ctx.user_id,
    )
    try:
        yield AuthenticatedPrincipal(user=user_ctx, access_token=token)
    finally:
        reset_log_context(tokens)


async def get_current_user(
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> UserContext:
    """快捷提取当前已认证 UserContext。"""
    return principal.user


async def require_admin(
    user: UserContext = Depends(get_current_user),
) -> UserContext:
    """严格校验车间主管（admin）角色权限。"""
    if user.role != UserRole.ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"权限不足：仅车间主管（admin）可执行该操作，当前角色为 {user.role.value}",
        )
    return user


async def db_session_dep() -> AsyncIterator[AsyncSession]:
    """透出异步数据库会话依赖。"""
    async for session in get_db_session():
        yield session
