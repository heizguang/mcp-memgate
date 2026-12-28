"""身份认证与 JWT 签发/登出吊销接口（支持登录防暴力破解限流与多厂区三级角色登录）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    AuthenticatedPrincipal,
    db_session_dep,
    get_current_principal,
    get_current_user,
)
from app.config import get_settings
from app.infra.logging_conf import generate_trace_id, get_logger, trace_id_var
from app.infra.redis_client import SlidingWindowRateLimiter
from app.infra.security import create_access_token, revoke_token_jti, verify_password
from app.mcp_gateway.audit import write_audit_standalone
from app.models.orm import User
from app.models.schemas import AuditDecision, UserContext

logger = get_logger(__name__)
router = APIRouter(prefix="/api/v1/auth", tags=["身份认证"])


class LoginRequest(BaseModel):
    """登录请求体（支持 user_id 或 username 任一标识）。"""

    tenant_id: str = Field(..., min_length=1, max_length=64, description="厂区/租户ID，如 plant_a")
    account: str = Field(..., min_length=1, max_length=64, description="用户ID或用户名")
    password: str = Field(..., min_length=1, max_length=128, description="登录密码")


class LoginResponse(BaseModel):
    """登录响应体。"""

    access_token: str
    token_type: str = "bearer"
    tenant_id: str
    user_id: str
    username: str
    role: str


@router.post("/login", response_model=LoginResponse, summary="多租户角色登录并签发 JWT")
async def login(
    req: LoginRequest,
    request: Request,
    session: AsyncSession = Depends(db_session_dep),
) -> LoginResponse:
    """校验租户账号与 PBKDF2 密码哈希（带分钟级滑动窗口防爆破限流），返回带 jti 的 JWT。"""
    settings = get_settings()
    client_ip = (
        request.headers.get("X-Real-IP")
        or (request.client.host if request.client else "local")
    ).strip()
    try:
        allowed, _ = await SlidingWindowRateLimiter().check_and_record(
            tenant_id=req.tenant_id.strip(),
            user_id=f"ip:{client_ip}:{req.account.strip()}",
            tool_name="auth_login",
            limit_per_min=settings.login_rate_limit_per_min,
        )
        if not allowed:
            req_trace = trace_id_var.get()
            if not req_trace or req_trace == "-":
                req_trace = request.headers.get("X-Trace-Id") or generate_trace_id()
            try:
                await write_audit_standalone(
                    trace_id=req_trace,
                    tenant_id=req.tenant_id.strip(),
                    user_id=req.account.strip(),
                    action_type="POLICY_DENY",
                    target="auth_login",
                    decision=AuditDecision.DENY,
                    detail_json={
                        "client_ip": client_ip,
                        "account": req.account.strip(),
                        "limit_per_min": settings.login_rate_limit_per_min,
                        "reason": "登录尝试超过分钟级滑动窗口防爆破限流",
                    },
                )
            except Exception as audit_exc:  # noqa: BLE001
                logger.warning(
                    "登录限流审计写入失败",
                    extra={"extra_fields": {"error": str(audit_exc)}},
                )
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="登录尝试过于频繁，请 1 分钟后重试",
            )
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("登录限流检查降级放行", extra={"extra_fields": {"error": str(exc)}})

    user = await session.scalar(
        select(User).where(
            User.tenant_id == req.tenant_id.strip(),
            or_(User.user_id == req.account.strip(), User.username == req.account.strip()),
        )
    )
    if user is None or user.status != 1 or not verify_password(req.password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="厂区租户、账号或密码错误，或账号已被禁用",
        )

    token = create_access_token(
        tenant_id=user.tenant_id,
        user_id=user.user_id,
        username=user.username,
        role=user.role,
    )
    return LoginResponse(
        access_token=token,
        tenant_id=user.tenant_id,
        user_id=user.user_id,
        username=user.username,
        role=user.role,
    )


@router.post("/logout", summary="主动注销当前 JWT 令牌（写入 Redis 吊销黑名单）")
async def logout(
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> dict[str, object]:
    """吊销当前 JWT，后续携带该旧令牌的请求将立即返回 401。"""
    await revoke_token_jti(principal.jti, principal.exp)
    return {"logged_out": True, "message": "当前会话令牌已注销吊销"}


@router.get("/me", response_model=UserContext, summary="获取当前登录用户上下文")
async def get_me(user: UserContext = Depends(get_current_user)) -> UserContext:
    """返回当前 JWT 对应的租户、用户与角色信息。"""
    return user


@router.get("/demo-accounts", summary="获取演示环境内置多角色账号列表（不含密码）")
async def list_demo_accounts(
    session: AsyncSession = Depends(db_session_dep),
) -> dict[str, object]:
    """供演示控制台展示可切换的厂区角色清单（生产环境可通过 ENABLE_DEMO_ACCOUNTS=false 关闭）。"""
    if not get_settings().enable_demo_accounts:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="生产环境已关闭演示账号枚举接口",
        )
    rows = (
        (
            await session.execute(
                select(User).where(User.status == 1).order_by(User.tenant_id, User.role)
            )
        )
        .scalars()
        .all()
    )
    return {
        "accounts": [
            {
                "tenant_id": u.tenant_id,
                "user_id": u.user_id,
                "username": u.username,
                "role": u.role,
            }
            for u in rows
        ]
    }
