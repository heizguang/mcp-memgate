"""确定性 PII 与密钥正则拦截器（代码级安全闸门，不依赖大模型自我约束）。

拦截目标：
1. 内网 IP 地址（10.x / 172.16-31.x / 192.168.x）；
2. 中国大陆 11 位手机号；
3. 18 位中国居民身份证号；
4. API Key / GitHub Token / AWS Key / JWT / Bearer Token 等密钥凭证；
5. 明文口令 / 登录密码（如 密码xxx、password=xxx）；
6. 邮箱地址（防止泄露外部人员或内部维护邮箱）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field


@dataclass(frozen=True)
class PiiCheckResult:
    """敏感信息检测与脱敏结果。"""

    flagged: bool
    matched_rules: list[str] = field(default_factory=list)
    sanitized_text: str = ""


_PII_RULES: list[tuple[str, re.Pattern[str], str]] = [
    (
        "private_ipv4",
        re.compile(
            r"(?<![0-9.])(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|"
            r"172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}|"
            r"192\.168\.\d{1,3}\.\d{1,3})(?![0-9.])"
        ),
        "[已拦截内网IP]",
    ),
    (
        "cn_mobile",
        re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),
        "[已拦截手机号]",
    ),
    (
        "cn_id_card",
        re.compile(
            r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}"
            r"(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"
        ),
        "[已拦截身份证号]",
    ),
    (
        "jwt_token",
        re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+(?![A-Za-z0-9_-])"),
        "[已拦截JWT令牌]",
    ),
    (
        "api_secret_prefix",
        re.compile(
            r"(?<![A-Za-z0-9_-])(?:sk-[A-Za-z0-9_-]{10,}|pk-[A-Za-z0-9_-]{10,}|"
            r"ghp_[A-Za-z0-9]{20,}|gho_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16})(?![A-Za-z0-9_-])"
        ),
        "[已拦截API密钥]",
    ),
    (
        "named_token_or_key",
        re.compile(
            r"(?i)(?:api[_-]?key|access[_-]?token|bearer[_-]?token|secret[_-]?key|auth[_-]?token)"
            r"\s*[:=：]\s*['\"]?[A-Za-z0-9._@#$%^&*!-]{6,}['\"]?"
        ),
        "[已拦截密钥配置]",
    ),
    (
        "password_credential",
        re.compile(
            r"(?i)(?:维护密码|登录密码|密码|口令|password|passwd|pwd)"
            r"\s*(?:[:：=]|是)?\s*[A-Za-z0-9@#$%^&*_!.-]{4,}"
        ),
        "[已拦截明文密码]",
    ),
    (
        "email_address",
        re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z])"),
        "[已拦截邮箱]",
    ),
]


def inspect_pii(text: str) -> PiiCheckResult:
    """扫描文本是否包含敏感信息或密钥；若命中则返回全部命中规则名与脱敏文本。"""
    if not text:
        return PiiCheckResult(flagged=False, matched_rules=[], sanitized_text="")

    matched: list[str] = []
    sanitized = text
    for rule_name, pattern, replacement in _PII_RULES:
        if pattern.search(sanitized):
            matched.append(rule_name)
            sanitized = pattern.sub(replacement, sanitized)

    return PiiCheckResult(
        flagged=bool(matched),
        matched_rules=matched,
        sanitized_text=sanitized,
    )
