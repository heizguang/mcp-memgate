"""Mem0 OSS (`mem0ai 2.2`) + Qdrant 持久化记忆适配器。

核心保障：
1. 在导入 mem0 之前将 MEM0_DIR 定向至项目 data/mem0 并关闭远端遥测，跨平台零权限报错；
2. 兼容 QDRANT_MODE=local（嵌入式本地目录，零部署）与 QDRANT_MODE=server（独立二进制服务）；
3. 严格租户隔离：使用 `tenant_id:user_id` 复合作用域 + metadata.tenant_id 双重过滤；
4. 所有同步 Mem0 SDK 调用通过 `asyncio.to_thread` 放入线程池，严禁阻塞事件循环；
5. 内置优雅降级兜底：当向量库或 Embedding 网络异常时记录告警并返回空结果，不拖垮主对话链路。
"""

from __future__ import annotations

import asyncio
import os
import threading
from pathlib import Path
from typing import Any

from app.config import PROJECT_ROOT, Settings, get_settings
from app.infra.logging_conf import get_logger
from app.memory.hybrid_retriever import hybrid_rerank_memory_items

logger = get_logger(__name__)

# 在延迟导入 mem0 前预先配置本地数据目录与关闭遥测
_MEM0_DATA_DIR = (PROJECT_ROOT / "data" / "mem0").resolve()
_MEM0_DATA_DIR.mkdir(parents=True, exist_ok=True)
os.environ.setdefault("MEM0_DIR", str(_MEM0_DATA_DIR))
os.environ.setdefault("MEM0_TELEMETRY", "false")


def build_scoped_user_id(tenant_id: str, user_id: str) -> str:
    """构造带厂区租户前缀的个人作用域标识（用于个人偏好类记忆隔离）。"""
    return f"{tenant_id.strip()}:{user_id.strip()}"


def build_tenant_scope_id(tenant_id: str) -> str:
    """构造厂区级共享经验作用域标识（同厂区全员共享排障经验，跨厂区物理隔离）。"""
    return f"tenant:{tenant_id.strip()}"


def build_mem0_config(
    settings: Settings | None = None,
    *,
    local_qdrant_path_override: Path | None = None,
    history_db_path_override: Path | None = None,
    collection_name_override: str | None = None,
) -> dict[str, Any]:
    """根据平台配置生成 Mem0 `Memory.from_config(...)` 配置字典。"""
    cfg = settings or get_settings()
    collection = collection_name_override or cfg.qdrant_collection

    qdrant_cfg: dict[str, Any] = {
        "collection_name": collection,
        "embedding_model_dims": cfg.embedding_dims,
    }
    if local_qdrant_path_override is not None:
        local_qdrant_path_override.mkdir(parents=True, exist_ok=True)
        qdrant_cfg["path"] = str(local_qdrant_path_override.resolve())
        qdrant_cfg["on_disk"] = True
    elif cfg.qdrant_mode == "server":
        qdrant_cfg["host"] = cfg.qdrant_host
        qdrant_cfg["port"] = cfg.qdrant_port
    else:
        qdrant_path = cfg.qdrant_resolved_local_path
        qdrant_path.mkdir(parents=True, exist_ok=True)
        qdrant_cfg["path"] = str(qdrant_path)
        qdrant_cfg["on_disk"] = True

    history_db = history_db_path_override or (_MEM0_DATA_DIR / "history.db")
    history_db.parent.mkdir(parents=True, exist_ok=True)

    return {
        "vector_store": {
            "provider": "qdrant",
            "config": qdrant_cfg,
        },
        "embedder": {
            "provider": "openai",
            "config": {
                "model": cfg.embedding_model,
                "api_key": cfg.embedding_api_key,
                "openai_base_url": cfg.embedding_base_url,
                # 注意：非 Matryoshka 后端（如硅基流动 BAAI/bge-m3）拒绝请求体携带 dimensions 参数，
                # 向量维度已在 Qdrant vector_store.config.embedding_model_dims 中精确声明。
            },
        },
        "llm": {
            "provider": "openai",
            "config": {
                "model": cfg.llm_extract_model,
                "api_key": cfg.llm_api_key,
                "openai_base_url": cfg.llm_base_url,
            },
        },
        "history_db_path": str(history_db.resolve()),
    }


class Mem0Adapter:
    """线程安全的 Mem0 异步封装适配器（支持依赖注入自定义实例与降级兜底）。"""

    def __init__(
        self,
        *,
        memory_instance: Any | None = None,
        config_dict: dict[str, Any] | None = None,
    ) -> None:
        self._memory = memory_instance
        self._config_dict = config_dict
        self._init_lock = threading.Lock()

    def _get_memory(self) -> Any:
        """延迟初始化 Mem0 实例，避免模块导入时即触发网络或本地文件锁。"""
        if self._memory is None:
            with self._init_lock:
                if self._memory is None:
                    from mem0 import Memory

                    cfg = self._config_dict or build_mem0_config()
                    self._memory = Memory.from_config(cfg)
                    logger.info(
                        "Mem0 持久化记忆实例初始化完成",
                        extra={
                            "extra_fields": {
                                "collection": cfg["vector_store"]["config"]["collection_name"],
                                "mode": "server"
                                if "host" in cfg["vector_store"]["config"]
                                else "local",
                            }
                        },
                    )
        return self._memory

    def close(self) -> None:
        """显式关闭本地 Qdrant 客户端释放文件锁（测试与进程退出时调用）。"""
        if self._memory is None:
            return
        try:
            vs = getattr(self._memory, "vector_store", None)
            client = getattr(vs, "client", None)
            if client is not None and hasattr(client, "close"):
                client.close()
        except Exception as exc:  # noqa: BLE001
            logger.warning("关闭 Qdrant 客户端时出现非致命异常", extra={"extra_fields": {"error": str(exc)}})
        finally:
            self._memory = None

    async def add_confirmed_memory(
        self,
        *,
        tenant_id: str,
        user_id: str,
        content: str,
        device_code: str | None = None,
        category: str = "fault_exp",
        candidate_id: str | None = None,
    ) -> str:
        """经人工确认后，使用 infer=False 将标准化记忆精准写入 Mem0 + Qdrant。

        经验共享策略：
        - 故障排障/流程/规范（fault_exp / workflow / constraint）写入厂区共享命名空间 `tenant:{tenant_id}`，
          同厂区全体工程师与主管均可跨会话召回复用，同时对其他厂区保持物理强隔离；
        - 个人偏好（preference）写入 `tenant_id:user_id` 个人隔离命名空间。
        """
        scope = "user" if category == "preference" else "tenant"
        scoped_uid = (
            build_scoped_user_id(tenant_id, user_id)
            if scope == "user"
            else build_tenant_scope_id(tenant_id)
        )
        metadata: dict[str, Any] = {
            "tenant_id": tenant_id,
            "raw_user_id": user_id,
            "scope": scope,
            "category": category,
        }
        if device_code:
            metadata["device_code"] = device_code.strip().upper()
        if candidate_id:
            metadata["candidate_id"] = candidate_id

        def _sync_add() -> Any:
            mem = self._get_memory()
            return mem.add(
                content,
                user_id=scoped_uid,
                metadata=metadata,
                infer=False,
            )

        raw_result = await asyncio.to_thread(_sync_add)
        results = raw_result.get("results", []) if isinstance(raw_result, dict) else []
        if results and isinstance(results[0], dict) and results[0].get("id"):
            return str(results[0]["id"])
        if isinstance(raw_result, dict) and raw_result.get("id"):
            return str(raw_result["id"])
        raise RuntimeError(f"Mem0 写入未返回有效记忆 ID：{raw_result!r}")

    async def search_memories(
        self,
        *,
        tenant_id: str,
        user_id: str,
        query: str,
        device_code: str | None = None,
        top_k: int | None = None,
        threshold: float | None = None,
    ) -> list[dict[str, Any]]:
        """检索当前厂区共享维修经验 + 个人偏好记忆（严格按 tenant_id 隔离，异常自动降级）。"""
        settings = get_settings()
        limit = top_k if top_k is not None else settings.memory_top_k
        min_score = threshold if threshold is not None else settings.memory_score_threshold
        tenant_scope_uid = build_tenant_scope_id(tenant_id)
        personal_scope_uid = build_scoped_user_id(tenant_id, user_id)
        norm_device = device_code.strip().upper() if device_code else None

        def _sync_search_scope(scope_uid: str) -> list[dict[str, Any]]:
            filters: dict[str, Any] = {"user_id": scope_uid}
            if norm_device:
                filters["device_code"] = norm_device
            mem = self._get_memory()
            # 扩大一阶段稠密向量召回池，交由后续 BM25（代码加权）+ 向量 RRF 混合重排精排
            recall_limit = max(limit * 3, 15)
            raw_result = mem.search(
                query,
                top_k=recall_limit,
                filters=filters,
                threshold=min_score,
            )
            return raw_result.get("results", []) if isinstance(raw_result, dict) else list(raw_result or [])

        try:
            tenant_items, personal_items = await asyncio.gather(
                asyncio.to_thread(_sync_search_scope, tenant_scope_uid),
                asyncio.to_thread(_sync_search_scope, personal_scope_uid),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Mem0 长期记忆检索异常，已自动降级为空上下文以保障主对话可用",
                extra={"extra_fields": {"error": str(exc), "device_code": device_code}},
            )
            return []

        merged: dict[str, dict[str, Any]] = {}
        for item in [*tenant_items, *personal_items]:
            if not isinstance(item, dict):
                continue
            meta = item.get("metadata") or {}
            # 二次确定性租户隔离校验：绝不放行其他厂区记忆
            if meta.get("tenant_id") and meta.get("tenant_id") != tenant_id:
                continue
            score = float(item.get("score") or 0.0)
            if score < min_score:
                continue
            item_id = str(item.get("id") or "")
            existing = merged.get(item_id)
            if existing is None or score > existing["score"]:
                merged[item_id] = {
                    "id": item_id,
                    "memory": str(item.get("memory") or ""),
                    "score": round(score, 4),
                    "device_code": meta.get("device_code"),
                    "category": meta.get("category"),
                    "metadata": meta,
                }
        ranked = hybrid_rerank_memory_items(query, list(merged.values()), top_k=limit)
        return ranked

    async def delete_memory(self, memory_id: str) -> bool:
        """从 Mem0 + Qdrant 删除指定记忆条目。"""
        if not memory_id:
            return False

        def _sync_delete() -> None:
            mem = self._get_memory()
            mem.delete(memory_id)

        try:
            await asyncio.to_thread(_sync_delete)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "删除 Mem0 记忆失败",
                extra={"extra_fields": {"memory_id": memory_id, "error": str(exc)}},
            )
            return False


_default_adapter: Mem0Adapter | None = None


def get_mem0_adapter() -> Mem0Adapter:
    """获取进程级共享 Mem0 适配器实例。"""
    global _default_adapter
    if _default_adapter is None:
        _default_adapter = Mem0Adapter()
    return _default_adapter


def close_mem0_adapter() -> None:
    """应用关闭时释放 Mem0 / Qdrant 资源。"""
    global _default_adapter
    if _default_adapter is not None:
        _default_adapter.close()
        _default_adapter = None
