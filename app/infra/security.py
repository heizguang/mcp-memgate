"""统一安全与认证工具：JWT 签发验签与吊销、密码哈希校验、确定性幂等键与审计参数脱敏。"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt

from app.config import get_settings
from app.infra.logging_conf import get_logger
from app.infra.redis_client import get_redis_client
from app.memory.pii_filter import inspect_pii
from app.models.schemas import UserRole

logger = get_logger(__name__)

# 审计入参敏感字段关键词（命中则整值脱敏）
_SENSITIVE_KEY_PATTERNS = (
    "password",
    "passwd",
    "secret",
    "token",
    "api_key",
    "apikey",
    "authorization",
    "credential",
    "id_card",
    "bank_card",
    "phone",
    "mobile",
)

_REVOKED_JTI_PREFIX = "memgate:revoked_jti:"


class AuthError(ValueError):
    """JWT 认证或身份解析异常（仅对外暴露友好脱敏文案，不透传底层库细节）。"""


def hash_password(password: str, salt: str = "memgate-demo-salt") -> str:
    """使用标准库 PBKDF2-SHA256 生成密码哈希。"""
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100_000)
    return f"pbkdf2_sha256${salt}${dk.hex()}"


def verify_password(password: str, password_hash: str) -> bool:
    """常量时间比对明文密码与存储哈希。"""
    parts = password_hash.split("$")
    if len(parts) != 3 or parts[0] != "pbkdf2_sha256":
        return False
    expected = hash_password(password, salt=parts[1])
    return hmac.compare_digest(expected, password_hash)


def create_access_token(
    *,
    tenant_id: str,
    user_id: str,
    username: str,
    role: UserRole | str,
    expire_minutes: int | None = None,
) -> str:
    """签发包含租户、角色与唯一 jti 声明的 JWT 访问令牌（支持登出吊销）。"""
    settings = get_settings()
    role_val = role.value if isinstance(role, UserRole) else UserRole(role).value
    now = datetime.now(UTC)
    ttl = expire_minutes if expire_minutes is not None else settings.jwt_expire_minutes
    payload = {
        "jti": uuid.uuid4().hex,
        "sub": user_id,
        "tenant_id": tenant_id,
        "username": username,
        "role": role_val,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=ttl)).timestamp()),
    }
    return jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)


def decode_access_token(token: str) -> dict[str, Any]:
    """校验 JWT 签名与有效期，提取可信租户与角色声明（屏蔽 PyJWT 底层错误细节）。"""
    settings = get_settings()
    try:
        payload = jwt.decode(
            token,
            settings.jwt_secret_key,
            algorithms=[settings.jwt_algorithm],
            options={"require": ["sub", "tenant_id", "role", "exp"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise AuthError("登录令牌已过期，请重新登录") from exc
    except jwt.InvalidTokenError as exc:
        raise AuthError("访问凭证无效或签名校验失败，请重新登录") from exc

    try:
        role = UserRole(str(payload["role"]))
    except ValueError as exc:
        raise AuthError("访问凭证角色声明无效，请重新登录") from exc

    return {
        "jti": str(payload.get("jti") or ""),
        "exp": int(payload.get("exp") or 0),
        "user_id": str(payload["sub"]),
        "tenant_id": str(payload["tenant_id"]),
        "username": str(payload.get("username") or payload["sub"]),
        "role": role,
    }


async def revoke_token_jti(jti: str, exp_timestamp: int) -> None:
    """将已登出的 JWT 唯一标识 jti 写入 Redis 吊销黑名单，TTL 与令牌剩余有效期对齐。"""
    if not jti:
        return
    remaining = max(60, int(exp_timestamp - datetime.now(UTC).timestamp()))
    try:
        client = get_redis_client()
        await client.set(f"{_REVOKED_JTI_PREFIX}{jti}", "1", ex=remaining)
    except Exception as exc:  # noqa: BLE001
        logger.warning("写入 JWT 吊销黑名单失败", extra={"extra_fields": {"error": str(exc)}})


async def is_token_revoked(jti: str) -> bool:
    """检查 JWT jti 是否已被登出吊销。"""
    if not jti:
        return False
    try:
        client = get_redis_client()
        return bool(await client.exists(f"{_REVOKED_JTI_PREFIX}{jti}"))
    except Exception:  # noqa: BLE001
        return False


def compute_idempotency_key(
    *,
    session_id: str,
    tool_name: str,
    args: dict[str, Any],
    turn_index: int = 0,
) -> str:
    """按规范公式 sha256(session+tool+canonical_args+turn) 计算确定性幂等键。"""
    canonical_args = json.dumps(args, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    raw = f"{session_id}|{tool_name}|{canonical_args}|{turn_index}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


_ALARM_CODE_RE = re.compile(r"\bE-[A-Z]{3,5}-\d{2}\b", re.IGNORECASE)


def compute_business_idempotency_key(
    *,
    tenant_id: str,
    tool_name: str,
    args: dict[str, Any],
    window_minutes: int = 10,
) -> str:
    """为 L1 写操作计算语义归一化业务幂等键（不依赖自由文本措辞，防止大模型换词重复建单）。"""
    device_code = str(args.get("device_code") or "").strip().upper()
    combined_text = f"{args.get('fault_summary', '')} {args.get('root_cause', '')}"
    alarm_match = _ALARM_CODE_RE.search(combined_text)
    fault_anchor = alarm_match.group(0).upper() if alarm_match else "GENERAL"
    time_bucket = int(datetime.now(UTC).timestamp() // (max(1, window_minutes) * 60))
    raw = f"biz|{tenant_id}|{tool_name}|{device_code}|{fault_anchor}|{time_bucket}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _sanitize_value(value: Any) -> Any:
    if isinstance(value, dict):
        return sanitize_args_for_audit(value)
    if isinstance(value, list):
        return [_sanitize_value(v) for v in value]
    if isinstance(value, str):
        pii = inspect_pii(value)
        return pii.sanitized_text if pii.flagged else value
    return value


def sanitize_args_for_audit(args: dict[str, Any]) -> dict[str, Any]:
    """对落库 `tool_executions.args_json` 与 `audit_logs.detail_json` 的入参做敏感信息脱敏。"""
    cleaned: dict[str, Any] = {}
    for key, value in args.items():
        lowered = key.lower()
        if any(pattern in lowered for pattern in _SENSITIVE_KEY_PATTERNS):
            cleaned[key] = "***已脱敏***"
        else:
            cleaned[key] = _sanitize_value(value)
    return cleaned
