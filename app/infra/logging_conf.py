"""结构化 JSON 日志配置与全链路上下文透传（trace_id / tenant_id / user_id）。"""

from __future__ import annotations

import json
import logging
import sys
import uuid
from contextvars import ContextVar, Token
from datetime import datetime, timezone
from typing import Any

# 全链路追踪上下文变量，支持异步协程间自动隔离与透传
trace_id_var: ContextVar[str] = ContextVar("trace_id", default="-")
tenant_id_var: ContextVar[str] = ContextVar("tenant_id", default="-")
user_id_var: ContextVar[str] = ContextVar("user_id", default="-")


def generate_trace_id() -> str:
    """生成全链路唯一追踪 ID。"""
    return f"tr-{uuid.uuid4().hex[:16]}"


def bind_log_context(
    *,
    trace_id: str | None = None,
    tenant_id: str | None = None,
    user_id: str | None = None,
) -> dict[str, Token[str]]:
    """向当前协程上下文绑定链路字段，返回用于恢复的 Token 映射。"""
    tokens: dict[str, Token[str]] = {}
    if trace_id is not None:
        tokens["trace_id"] = trace_id_var.set(trace_id)
    if tenant_id is not None:
        tokens["tenant_id"] = tenant_id_var.set(tenant_id)
    if user_id is not None:
        tokens["user_id"] = user_id_var.set(user_id)
    return tokens


def reset_log_context(tokens: dict[str, Token[str]]) -> None:
    """根据 Token 恢复协程上下文，避免串号。"""
    mapping = {
        "trace_id": trace_id_var,
        "tenant_id": tenant_id_var,
        "user_id": user_id_var,
    }
    for key, token in tokens.items():
        if key in mapping:
            mapping[key].reset(token)


class JsonLogFormatter(logging.Formatter):
    """输出结构化 JSON 日志，强制携带 trace_id / tenant_id / user_id。"""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "trace_id": getattr(record, "trace_id", None) or trace_id_var.get(),
            "tenant_id": getattr(record, "tenant_id", None) or tenant_id_var.get(),
            "user_id": getattr(record, "user_id", None) or user_id_var.get(),
            "message": record.getMessage(),
        }
        extra_fields = getattr(record, "extra_fields", None)
        if isinstance(extra_fields, dict):
            payload.update(extra_fields)
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def setup_logging(level: str = "INFO") -> None:
    """初始化根日志器为结构化 JSON 输出格式。"""
    root_logger = logging.getLogger()
    root_logger.setLevel(level.upper())

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonLogFormatter())

    root_logger.handlers.clear()
    root_logger.addHandler(handler)

    # 降低第三方库嘈杂日志级别
    for noisy in ("uvicorn.access", "httpx", "httpcore", "aiomysql"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def get_logger(name: str) -> logging.Logger:
    """获取具名日志器。"""
    return logging.getLogger(name)
