"""确定性 PII 与密钥正则拦截器（代码级安全闸门，不依赖大模型自我约束）。

拦截目标（含全角标点/数字、零宽字符、分隔符混淆、中文数字手机号与主流云密钥变体抗绕过）：
1. 内网 IP 地址（10.x / 172.16-31.x / 192.168.x，支持全角点、空格、[dot]/(dot)、下划线变体）；
2. 中国大陆 11 位手机号（含 (+86) / +86 / 86 / ./_/-///空格 / 零宽字符 / 11 位连续中文数字变体）；
3. 18 位中国居民身份证号（含空格/连字符/点号/下划线/零宽变体）；
4. 16~19 位银行卡号（经 Luhn 校验/BIN 前缀/上下文判定，支持 ./_/- /空格变体，避免误伤设备编号）；
5. API Key / GitHub / AWS / 阿里云 LTAI / 腾讯云 AKID / Anthropic / HuggingFace / GitLab / Google / JWT / Bearer(:) / 私钥块 / 高熵命名密钥；
6. 明文口令 / 登录密码 / 秘钥 / 秘匙 / 通行码 / 密保码 / pass（排除“密码锁”“无密码”等正常工业词防误报）；
7. 邮箱地址（支持全角 ＠/． 与 [at]/(at)/[dot]/(dot) 混淆变体）。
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


_FULLWIDTH_MAP = str.maketrans(
    "０１２３４５６７８９＋－—–－．。＠：＝＿／　",
    "0123456789+----..@:=_/ ",
)
_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u2060\ufeff]")

# 仅将“连续 11 位中文手机号数字（以 一/幺 + 三-九 开头）”归一为阿拉伯数字，严防误伤“三级温差”“四级活塞环”等工业词
_CN_DIGIT_MAP = {
    "零": "0",
    "〇": "0",
    "一": "1",
    "幺": "1",
    "壹": "1",
    "二": "2",
    "两": "2",
    "贰": "2",
    "三": "3",
    "叁": "3",
    "四": "4",
    "肆": "4",
    "五": "5",
    "伍": "5",
    "六": "6",
    "陆": "6",
    "七": "7",
    "柒": "7",
    "八": "8",
    "捌": "8",
    "九": "9",
    "玖": "9",
}
_CN_MOBILE_SPOKEN_RE = re.compile(
    r"[一幺壹][三叁四肆五伍六陆七柒八捌九玖](?:[\s\-·]*[零〇一幺壹二两贰三叁四肆五伍六陆七柒八捌九玖]){9}"
)

# 混淆符号还原（仅用于防绕过扫描）
_OBFUSCATED_AT_RE = re.compile(r"\s*(?:\[at\]|\(at\)|\{at\})\s*", re.IGNORECASE)
_OBFUSCATED_DOT_RE = re.compile(r"\s*(?:\[dot\]|\(dot\)|\{dot\})\s*", re.IGNORECASE)

# 手机号变体：兼容 (+86) / +86 / 86 及 空格 / - / . / _ / / 分隔（前瞻排除小数点/版本号如 C14.143 20120427）
_CN_MOBILE_VARIANT_RE = re.compile(
    r"(?<![0-9A-Za-z.])(?:\(\+?0?86\)|\+?0?86)?[\s\-._/]?1[3-9]\d[\s\-._/]?\d{4}[\s\-._/]?\d{4}(?!\d)"
)

# 身份证变体：兼容 空格 / - / . / _ 分隔
_CN_ID_CARD_RE = re.compile(
    r"(?<!\d)[1-9]\d{5}[\s\-._]?(?:19|20)\d{2}"
    r"(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])[\s\-._]?\d{3}[\dXx](?!\d)"
)

# 内网 IPv4 变体：兼容 空格/点号/下划线 分隔（如 192 . 168 . 1 . 100 / 10_0_15_66）
_SEP_IP = r"(?:\s*\.\s*|_)"
_PRIVATE_IPV4_RE = re.compile(
    rf"(?<![0-9.])(?:10{_SEP_IP}\d{{1,3}}{_SEP_IP}\d{{1,3}}{_SEP_IP}\d{{1,3}}|"
    rf"172{_SEP_IP}(?:1[6-9]|2\d|3[01]){_SEP_IP}\d{{1,3}}{_SEP_IP}\d{{1,3}}|"
    rf"192{_SEP_IP}168{_SEP_IP}\d{{1,3}}{_SEP_IP}\d{{1,3}})(?![0-9.])"
)

# 候选银行卡数字序列（16~19位，支持连续或 空格/连字符/点/下划线 分段）
_BANK_CARD_CANDIDATE_RE = re.compile(r"(?<!\d)(?:\d[\s\-._]{0,2}){15,18}\d(?!\d)")
_BANK_BIN_PREFIX_RE = re.compile(r"^(?:62\d{14,17}|4\d{15}|5[1-5]\d{14}|6011\d{12}|35\d{14})$")
_BANK_CONTEXT_RE = re.compile(r"(?:银行卡|卡号|储蓄卡|借记卡|信用卡|报销卡|工资卡|银行账[户号]|结账卡|card)", re.IGNORECASE)

# 正常工业语境“密码”误报白名单（例如“密码锁外壳松动”“无密码要求”）
_PASSWORD_BENIGN_BEFORE_RE = re.compile(r"(?:无|免|不需|无需|取消|关闭)\s*$")
_PASSWORD_BENIGN_AFTER_RE = re.compile(r"^(?:锁|门|箱|柜|键盘|开关|按钮|面板|要求|保护|策略|复杂度)")

_PII_RULES: list[tuple[str, re.Pattern[str], str]] = [
    (
        "private_ipv4",
        _PRIVATE_IPV4_RE,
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
        re.compile(r"(?i)\bBearer\s*[:=]?\s+[A-Za-z0-9._~+/-]{14,}=*"),
        "[已拦截Bearer令牌]",
    ),
    (
        "api_secret_prefix",
        re.compile(
            r"(?<![A-Za-z0-9_-])(?:"
            r"sk-ant-[A-Za-z0-9_-]{10,}|"
            r"sk-[A-Za-z0-9_-]{10,}|"
            r"pk-[A-Za-z0-9_-]{10,}|"
            r"ghp_[A-Za-z0-9]{20,}|gho_[A-Za-z0-9]{20,}|"
            r"AKIA[0-9A-Z]{16}|"
            r"LTAI[A-Za-z0-9]{12,}|"
            r"AKID[A-Za-z0-9]{16,}|"
            r"hf_[A-Za-z0-9]{16,}|"
            r"glpat-[A-Za-z0-9_-]{14,}|"
            r"AIza[0-9A-Za-z_-]{20,}|"
            r"xox[baprs]-[A-Za-z0-9-]{12,}"
            r")(?![A-Za-z0-9_-])"
        ),
        "[已拦截API密钥]",
    ),
    (
        "named_token_or_key",
        re.compile(
            r"(?i)(?:api[_-]?key|access[_-]?token|refresh[_-]?token|bearer[_-]?token|"
            r"secret[_-]?key|auth[_-]?token|app[_-]?secret|client[_-]?secret|"
            r"秘钥|密钥|秘匙)"
            r"\s*(?:[:=]|是|为)?\s*['\"]?[A-Za-z0-9._@#$%^&*!+/-]{6,}['\"]?"
        ),
        "[已拦截密钥配置]",
    ),
    (
        "email_address",
        re.compile(
            r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z])"
        ),
        "[已拦截邮箱]",
    ),
]

_PASSWORD_CRED_RE = re.compile(
    r"(?i)(?:维护密码|登录密码|维护口令|登录口令|维护密保码|密保码|通行码|密码|口令|password|passwd|pwd|(?<![A-Za-z])pass(?=\s*[:=]))"
    r"\s*(?:[:=]|是|为)?\s*([A-Za-z0-9@#$%^&*_!.-]{4,})"
)


def _normalize_for_pii(text: str) -> str:
    """抗混淆预处理：剥离零宽字符、全角归一、还原 [at]/[dot] 与 11 位中文手机号数字。"""
    s = _ZERO_WIDTH_RE.sub("", text)
    s = s.translate(_FULLWIDTH_MAP)
    s = _OBFUSCATED_AT_RE.sub("@", s)
    s = _OBFUSCATED_DOT_RE.sub(".", s)

    def _cn_mobile_repl(match: re.Match[str]) -> str:
        raw = match.group(0)
        digits = "".join(_CN_DIGIT_MAP[ch] for ch in raw if ch in _CN_DIGIT_MAP)
        return digits if len(digits) == 11 else raw

    return _CN_MOBILE_SPOKEN_RE.sub(_cn_mobile_repl, s)


def _mask_password_credentials(text: str) -> tuple[str, bool]:
    """扫描明文口令/密码凭据，同时结合前后文排除“密码锁”“无密码”等正常工业词汇。"""
    found = False

    def _repl(match: re.Match[str]) -> str:
        nonlocal found
        before = text[max(0, match.start() - 6) : match.start()]
        after_kw = text[match.start() : match.end()]
        if _PASSWORD_BENIGN_BEFORE_RE.search(before):
            return match.group(0)
        # 仅取密码/口令词后的紧邻中文校验，排除“密码锁/密码要求”
        kw_match = re.match(r"(?i)(?:维护密码|登录密码|维护口令|登录口令|维护密保码|密保码|通行码|密码|口令|password|passwd|pwd|pass)", after_kw)
        if kw_match:
            tail_in_orig = text[match.start() + kw_match.end() : match.start() + kw_match.end() + 4]
            if _PASSWORD_BENIGN_AFTER_RE.match(tail_in_orig):
                return match.group(0)
        secret_val = match.group(1)
        # 排除纯英文常见词（如 pass 后跟正常英文单词 without digits/symbols 且无冒号等号）
        if re.match(r"(?i)^pass\s+[a-z]+$", match.group(0)) and ":" not in match.group(0) and "=" not in match.group(0):
            return match.group(0)
        if not secret_val:
            return match.group(0)
        found = True
        return "[已拦截明文密码]"

    return _PASSWORD_CRED_RE.sub(_repl, text), found


def _luhn_valid(digits: str) -> bool:
    """Luhn 模 10 校验，用于精准识别银行卡号同时避免误报普通长编号。"""
    if not (16 <= len(digits) <= 19) or not digits.isdigit():
        return False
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
        digits = re.sub(r"[\s\-._]", "", raw)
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
    """扫描文本是否包含敏感信息或密钥；含抗混淆归一与误报白名单，不留明文泄露。"""
    if not text:
        return PiiCheckResult(flagged=False, matched_rules=[], sanitized_text="", raw_sha256="")

    raw_sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
    normalized = _normalize_for_pii(text)
    matched: list[str] = []
    sanitized = normalized

    for rule_name, pattern, replacement in _PII_RULES:
        if pattern.search(sanitized):
            matched.append(rule_name)
            sanitized = pattern.sub(replacement, sanitized)

    sanitized, has_pwd = _mask_password_credentials(sanitized)
    if has_pwd:
        matched.append("password_credential")

    sanitized, has_bank_card = _mask_bank_cards(sanitized)
    if has_bank_card:
        matched.append("bank_card")

    return PiiCheckResult(
        flagged=bool(matched),
        matched_rules=matched,
        sanitized_text=sanitized,
        raw_sha256=raw_sha256,
    )
