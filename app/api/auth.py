"""身份认证与 JWT 签发接口（支持多厂区租户三级角色登录）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import db_session_dep, get_current_user
from app.infra.security import create_access_token, verify_password
from app.models.orm import User
from app.models.schemas import UserContext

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
    session: AsyncSession = Depends(db_session_dep),
) -> LoginResponse:
    """校验租户账号与 PBKDF2 密码哈希，返回带租户与角色声明的 JWT 令牌。"""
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


@router.get("/me", response_model=UserContext, summary="获取当前登录用户上下文")
async def get_me(user: UserContext = Depends(get_current_user)) -> UserContext:
    """返回当前 JWT 对应的租户、用户与角色信息。"""
    return user


@router.get("/demo-accounts", summary="获取演示环境内置多角色账号列表（不含密码）")
async def list_demo_accounts(
    session: AsyncSession = Depends(db_session_dep),
) -> dict[str, object]:
    """供演示控制台展示可切换的厂区角色清单。"""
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
