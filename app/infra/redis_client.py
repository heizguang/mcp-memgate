"""异步 Redis 连接池、分布式防重入锁（Lua 释放）、ZSET 限流器与短期会话滑窗存储。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from redis.asyncio import Redis

from app.config import get_settings
from app.infra.logging_conf import get_logger

logger = get_logger(__name__)

# Lua 脚本：仅当锁的持有 Token 匹配时才删除键，防止误删他人持有的锁
_UNLOCK_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
else
    return 0
end
"""

# Lua 脚本：仅当锁的持有 Token 匹配时才续期 TTL，供看门狗安全延长锁有效期
_RENEW_LOCK_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('expire', KEYS[1], tonumber(ARGV[2]))
else
    return 0
end
"""

# Lua 脚本：原子执行 ZSET 滑动窗口限流校验（毫秒级时间戳）
_SLIDING_WINDOW_LUA = """
local key = KEYS[1]
local now_ms = tonumber(ARGV[1])
local window_ms = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local member = ARGV[4]

redis.call('ZREMRANGEBYSCORE', key, 0, now_ms - window_ms)
local count = redis.call('ZCARD', key)
if count >= limit then
    return {0, count}
end
redis.call('ZADD', key, now_ms, member)
redis.call('PEXPIRE', key, window_ms + 5000)
return {1, count + 1}
"""

_redis_client: Redis | None = None


def get_redis_client() -> Redis:
    """延迟初始化并返回全局异步 Redis 客户端。"""
    global _redis_client
    if _redis_client is None:
        settings = get_settings()
        _redis_client = Redis.from_url(
            settings.redis_url,
            encoding="utf-8",
            decode_responses=True,
            max_connections=50,
            socket_timeout=5.0,
            socket_connect_timeout=5.0,
        )
    return _redis_client


async def ping_redis() -> bool:
    """探测 Redis 连通性。"""
    client = get_redis_client()
    return bool(await client.ping())


async def close_redis() -> None:
    """关闭全局 Redis 连接池。"""
    global _redis_client
    if _redis_client is not None:
        await _redis_client.aclose()
        _redis_client = None


class SessionLock:
    """基于 Redis SET NX EX + Lua 原子续期看门狗与校验释放的会话级分布式防重入锁。"""

    def __init__(
        self,
        session_id: str,
        *,
        ttl_seconds: int | None = None,
        redis_client: Redis | None = None,
    ) -> None:
        settings = get_settings()
        self._redis = redis_client or get_redis_client()
        self._key = f"memgate:lock:sess:{session_id}"
        self._ttl = ttl_seconds or settings.session_lock_ttl_seconds
        self._token = uuid.uuid4().hex
        self._watchdog_task: asyncio.Task[None] | None = None

    async def acquire(self) -> bool:
        """尝试获取分布式锁，成功返回 True，锁已被占用返回 False。"""
        result = await self._redis.set(self._key, self._token, nx=True, ex=self._ttl)
        return bool(result)

    async def extend(self, ttl_seconds: int | None = None) -> bool:
        """使用 Lua 原子校验 Token 后延长锁 TTL，防止误续他人持有的锁。"""
        target_ttl = ttl_seconds or self._ttl
        renewed = await self._redis.eval(
            _RENEW_LOCK_LUA,
            1,
            self._key,
            self._token,
            str(target_ttl),
        )
        return bool(renewed)

    def start_watchdog(self, interval_seconds: float | None = None) -> None:
        """启动后台看门狗协程，按 TTL/3 周期自动续期，避免长链路推理触发锁提前过期。"""
        if self._watchdog_task is not None and not self._watchdog_task.done():
            return
        interval = interval_seconds if interval_seconds is not None else max(self._ttl / 3.0, 0.5)
        self._watchdog_task = asyncio.create_task(self._watchdog_loop(interval))

    async def _watchdog_loop(self, interval_seconds: float) -> None:
        while True:
            await asyncio.sleep(interval_seconds)
            try:
                ok = await self.extend()
                if not ok:
                    return
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "会话分布式锁看门狗续期异常",
                    extra={"extra_fields": {"lock_key": self._key, "error": str(exc)}},
                )
                return

    async def stop_watchdog(self) -> None:
        """停止并回收看门狗后台续期任务，防止协程泄漏。"""
        task = self._watchdog_task
        self._watchdog_task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def release(self) -> bool:
        """先停止看门狗，再使用 Lua 原子校验 Token 释放锁。"""
        await self.stop_watchdog()
        released = await self._redis.eval(_UNLOCK_LUA, 1, self._key, self._token)
        return bool(released)

    @asynccontextmanager
    async def hold(self, *, auto_renew: bool = False) -> AsyncIterator[bool]:
        """上下文管理器：进入时尝试加锁（可选开启看门狗续期），退出时保证安全释放。"""
        acquired = await self.acquire()
        if acquired and auto_renew:
            self.start_watchdog()
        try:
            yield acquired
        finally:
            if acquired:
                await self.release()


class SlidingWindowRateLimiter:
    """基于 Redis ZSET 的分钟级滑动窗口限流器。"""

    def __init__(self, redis_client: Redis | None = None) -> None:
        self._redis = redis_client or get_redis_client()

    async def check_and_record(
        self,
        *,
        tenant_id: str,
        user_id: str,
        tool_name: str,
        limit_per_min: int,
        window_ms: int = 60_000,
    ) -> tuple[bool, int]:
        """校验是否触发限流；返回 (是否允许通过, 当前窗口已调用次数)。"""
        key = f"memgate:rl:{tenant_id}:{user_id}:{tool_name}"
        now_ms = int(time.time() * 1000)
        member = f"{now_ms}-{uuid.uuid4().hex[:8]}"
        allowed, current_count = await self._redis.eval(
            _SLIDING_WINDOW_LUA,
            1,
            key,
            str(now_ms),
            str(window_ms),
            str(limit_per_min),
            member,
        )
        return bool(int(allowed)), int(current_count)


class ShortTermSessionStore:
    """短期会话滑窗存储（Redis List，默认保留最近 10 轮共 20 条消息，TTL 2 小时）。"""

    def __init__(self, redis_client: Redis | None = None) -> None:
        settings = get_settings()
        self._redis = redis_client or get_redis_client()
        self._max_messages = settings.session_history_max_turns * 2
        self._ttl_seconds = settings.session_ttl_seconds

    @staticmethod
    def _build_key(tenant_id: str, session_id: str) -> str:
        return f"memgate:sess:{tenant_id}:{session_id}"

    @staticmethod
    def _build_owner_key(tenant_id: str, raw_session_id: str) -> str:
        return f"memgate:sess_owner:{tenant_id}:{raw_session_id}"

    async def bind_owner(self, tenant_id: str, raw_session_id: str, user_id: str) -> None:
        """记录原始 session_id 的归属用户，用于删除会话时的跨用户越权拦截（403）。"""
        key = self._build_owner_key(tenant_id, raw_session_id)
        await self._redis.set(key, user_id, ex=self._ttl_seconds)

    async def get_owner(self, tenant_id: str, raw_session_id: str) -> str | None:
        """读取指定 session_id 的归属用户ID；若不存在则返回 None。"""
        key = self._build_owner_key(tenant_id, raw_session_id)
        owner = await self._redis.get(key)
        return str(owner) if owner else None

    async def clear_owner(self, tenant_id: str, raw_session_id: str) -> None:
        """清除会话归属记录。"""
        await self._redis.delete(self._build_owner_key(tenant_id, raw_session_id))

    async def append_messages(
        self,
        tenant_id: str,
        session_id: str,
        messages: list[dict[str, Any]],
    ) -> None:
        """追加会话消息并自动裁剪为最近 N 轮，刷新 TTL。"""
        if not messages:
            return
        key = self._build_key(tenant_id, session_id)
        serialized = [json.dumps(msg, ensure_ascii=False) for msg in messages]
        pipe = self._redis.pipeline()
        pipe.rpush(key, *serialized)
        pipe.ltrim(key, -self._max_messages, -1)
        pipe.expire(key, self._ttl_seconds)
        await pipe.execute()

    async def get_recent_messages(
        self,
        tenant_id: str,
        session_id: str,
    ) -> list[dict[str, Any]]:
        """读取当前会话最近 N 轮短期记忆消息。"""
        key = self._build_key(tenant_id, session_id)
        raw_items = await self._redis.lrange(key, 0, -1)
        return [json.loads(item) for item in raw_items]

    async def clear(self, tenant_id: str, session_id: str) -> None:
        """清空指定会话的短期缓存。"""
        key = self._build_key(tenant_id, session_id)
        await self._redis.delete(key)
