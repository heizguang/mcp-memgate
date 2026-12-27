"""统一时区与 ISO 8601 时间格式化工具（Asia/Shanghai +08:00）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

SHANGHAI_TZ = timezone(timedelta(hours=8))


def now_shanghai() -> datetime:
    """返回带 +08:00 时区偏移的当前北京时间。"""
    return datetime.now(SHANGHAI_TZ)


def now_shanghai_naive() -> datetime:
    """返回用于 MySQL DATETIME 列落库的无时区北京时间（与 +08:00 口径严格一致）。"""
    return now_shanghai().replace(tzinfo=None)


def to_iso_shanghai(dt: datetime | None) -> str | None:
    """将数据库 DATETIME（按北京时间口径存储）或带时区时间统一格式化为 ISO 8601（+08:00）。"""
    if dt is None:
        return None
    aware = dt.replace(tzinfo=SHANGHAI_TZ) if dt.tzinfo is None else dt.astimezone(SHANGHAI_TZ)
    return aware.isoformat(timespec="seconds")


def compute_age_minutes(dt: datetime | None) -> int | None:
    """计算指定时间距今分钟数（非负整数），用于评估传感器数据新鲜度。"""
    if dt is None:
        return None
    aware = dt.replace(tzinfo=SHANGHAI_TZ) if dt.tzinfo is None else dt.astimezone(SHANGHAI_TZ)
    delta = now_shanghai() - aware
    return max(0, int(delta.total_seconds() // 60))
