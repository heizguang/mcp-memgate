"""统一安全与认证工具：JWT 签发验签、密码哈希校验、确定性幂等键与审计参数脱敏。"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt

from app.config import get_settings
from app.models.schemas import UserRole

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
    "phone",
    "mobile",
)

# 审计字符串值内的常见 PII/密钥正则脱敏
_PHONE_RE = re.compile(r"(?<!\d)(1[3-9]\d)\d{4}(\d{4})(?!\d)")
_PRIVATE_IP_RE = re.compile(
    r"(?<![0-9.])(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|"
    r"172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}|"
    r"192\.168\.\d{1,3}\.\d{1,3})(?![0-9.])"
)
_SECRET_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?:sk-[A-Za-z0-9_-]{12,}|pk-[A-Za-z0-9_-]{12,}|ghp_[A-Za-z0-9]{20,})(?![A-Za-z0-9_-])"
)


class AuthError(ValueError):
    """JWT 认证或身份解析异常。"""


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
    """签发包含租户与角色声明的 JWT 访问令牌。"""
    settings = get_settings()
    role_val = role.value if isinstance(role, UserRole) else UserRole(role).value
    now = datetime.now(UTC)
    ttl = expire_minutes if expire_minutes is not None else settings.jwt_expire_minutes
    payload = {
        "sub": user_id,
        "tenant_id": tenant_id,
        "username": username,
        "role": role_val,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=ttl)).timestamp()),
    }
    return jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)


def decode_access_token(token: str) -> dict[str, Any]:
    """校验 JWT 签名与有效期，提取可信租户与角色声明。"""
    settings = get_settings()
    try:
        payload = jwt.decode(
            token,
            settings.jwt_secret_key,
            algorithms=[settings.jwt_algorithm],
            options={"require": ["sub", "tenant_id", "role", "exp"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise AuthError("登录令牌已过期，请重新认证") from exc
    except jwt.InvalidTokenError as exc:
        raise AuthError(f"无效的认证令牌：{exc}") from exc

    try:
        role = UserRole(str(payload["role"]))
    except ValueError as exc:
        raise AuthError(f"令牌包含非法角色：{payload.get('role')}") from exc

    return {
        "user_id": str(payload["sub"]),
        "tenant_id": str(payload["tenant_id"]),
        "username": str(payload.get("username") or payload["sub"]),
        "role": role,
    }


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


def _sanitize_value(value: Any) -> Any:
    if isinstance(value, dict):
        return sanitize_args_for_audit(value)
    if isinstance(value, list):
        return [_sanitize_value(v) for v in value]
    if isinstance(value, str):
        masked = _PHONE_RE.sub(r"\1****\2", value)
        masked = _PRIVATE_IP_RE.sub("[已脱敏内网IP]", masked)
        masked = _SECRET_TOKEN_RE.sub("[已脱敏密钥]", masked)
        return masked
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
