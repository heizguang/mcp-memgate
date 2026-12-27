"""确定性 PII 与密钥正则拦截器（代码级安全闸门，不依赖大模型自我约束）。

拦截目标（含全角数字与分隔符归一化抗绕过）：
1. 内网 IP 地址（10.x / 172.16-31.x / 192.168.x）；
2. 中国大陆 11 位手机号（含 +86 / 86 / 空格 / 连字符变体）；
3. 18 位中国居民身份证号（含空格/连字符变体）；
4. 16~19 位银行卡号（经 Luhn 校验避免误伤设备编号/时间戳）；
5. API Key / GitHub Token / AWS Key / JWT / Bearer Token / 私钥块 / 高熵命名密钥；
6. 明文口令 / 登录密码（如 密码xxx、password=xxx）；
7. 邮箱地址（防止泄露外部人员或内部维护邮箱）。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field


@dataclass(frozen=True)
class PiiCheckResult:
    """敏感信息检测与脱敏结果。"""

    flagged: bool
    matched_rules: list[str] = field(default_factory=list)
    sanitized_text: str = ""
    raw_sha256: str = ""


_FULLWIDTH_DIGITS = str.maketrans("０１２３４５６７８９＋－—–－", "0123456789+----")

# 手机号变体：兼容 +86 138-1234-5678 / 86 138 1234 5678 / 13812345678
_CN_MOBILE_VARIANT_RE = re.compile(
    r"(?<!\d)(?:\+?0?86[\s\-]?)?1[3-9]\d[\s\-]?\d{4}[\s\-]?\d{4}(?!\d)"
)

# 身份证变体：兼容 440106 19900512 3418 / 440106-19900512-3418
_CN_ID_CARD_RE = re.compile(
    r"(?<!\d)[1-9]\d{5}[\s\-]?(?:19|20)\d{2}"
    r"(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])[\s\-]?\d{3}[\dXx](?!\d)"
)

# 候选银行卡数字序列（16~19位，支持连续或空格/连字符分段）
_BANK_CARD_CANDIDATE_RE = re.compile(r"(?<!\d)(?:\d[\s\-]{0,2}){15,18}\d(?!\d)")
_BANK_BIN_PREFIX_RE = re.compile(r"^(?:62\d{14,17}|4\d{15}|5[1-5]\d{14}|6011\d{12}|35\d{14})$")
_BANK_CONTEXT_RE = re.compile(r"(?:银行卡|卡号|储蓄卡|借记卡|信用卡|报销卡|工资卡|银行账[户号]|card)", re.IGNORECASE)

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
        _CN_MOBILE_VARIANT_RE,
        "[已拦截手机号]",
    ),
    (
        "cn_id_card",
        _CN_ID_CARD_RE,
        "[已拦截身份证号]",
    ),
    (
        "private_key_block",
        re.compile(r"-----BEGIN\s+[A-Z0-9\s]*PRIVATE KEY-----", re.IGNORECASE),
        "[已拦截私钥]",
    ),
    (
        "jwt_token",
        re.compile(
            r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+(?![A-Za-z0-9_-])"
        ),
        "[已拦截JWT令牌]",
    ),
    (
        "bearer_token",
        re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]{14,}=*"),
        "[已拦截Bearer令牌]",
    ),
    (
        "api_secret_prefix",
        re.compile(
            r"(?<![A-Za-z0-9_-])(?:sk-[A-Za-z0-9_-]{10,}|pk-[A-Za-z0-9_-]{10,}|"
            r"ghp_[A-Za-z0-9]{20,}|gho_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|"
            r"xox[baprs]-[A-Za-z0-9-]{12,})(?![A-Za-z0-9_-])"
        ),
        "[已拦截API密钥]",
    ),
    (
        "named_token_or_key",
        re.compile(
            r"(?i)(?:api[_-]?key|access[_-]?token|refresh[_-]?token|bearer[_-]?token|"
            r"secret[_-]?key|auth[_-]?token|app[_-]?secret|client[_-]?secret)"
            r"\s*(?:[:=：]|是)\s*['\"]?[A-Za-z0-9._@#$%^&*!+/-]{6,}['\"]?"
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
        re.compile(
            r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z])"
        ),
        "[已拦截邮箱]",
    ),
]


def _luhn_valid(digits: str) -> bool:
    """Luhn 模 10 校验，用于精准识别银行卡号同时避免误报普通长编号。"""
    if not (16 <= len(digits) <= 19) or not digits.isdigit():
        return False
    # 排除全同数字或纯递增序列等无效串
    if len(set(digits)) <= 2:
        return False
    total = 0
    reverse_digits = digits[::-1]
    for idx, ch in enumerate(reverse_digits):
        n = int(ch)
        if idx % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def _mask_bank_cards(text: str) -> tuple[str, bool]:
    """扫描并拦截银行卡号：命中 Luhn 校验、主流发卡行 BIN 前缀（如银联 62）或卡号上下文即拦截。"""
    found = False

    def _repl(match: re.Match[str]) -> str:
        nonlocal found
        raw = match.group(0)
        digits = re.sub(r"[\s\-]", "", raw)
        if not (16 <= len(digits) <= 19) or not digits.isdigit():
            return raw
        if len(set(digits)) <= 2:
            return raw

        prefix_ctx = text[max(0, match.start() - 16) : match.start()]
        is_bank_card = (
            _luhn_valid(digits)
            or bool(_BANK_BIN_PREFIX_RE.match(digits))
            or bool(_BANK_CONTEXT_RE.search(prefix_ctx))
        )
        if is_bank_card:
            found = True
            return "[已拦截银行卡号]"
        return raw

    return _BANK_CARD_CANDIDATE_RE.sub(_repl, text), found


def inspect_pii(text: str) -> PiiCheckResult:
    """扫描文本是否包含敏感信息或密钥；含全角与分隔符变体归一化，不留明文泄露。"""
    if not text:
        return PiiCheckResult(flagged=False, matched_rules=[], sanitized_text="", raw_sha256="")

    raw_sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
    normalized = text.translate(_FULLWIDTH_DIGITS)
    matched: list[str] = []
    sanitized = normalized

    for rule_name, pattern, replacement in _PII_RULES:
        if pattern.search(sanitized):
            matched.append(rule_name)
            sanitized = pattern.sub(replacement, sanitized)

    sanitized, has_bank_card = _mask_bank_cards(sanitized)
    if has_bank_card:
        matched.append("bank_card")

    return PiiCheckResult(
        flagged=bool(matched),
        matched_rules=matched,
        sanitized_text=sanitized,
        raw_sha256=raw_sha256,
    )
