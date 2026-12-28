"""全局配置中心，基于 Pydantic Settings 读取环境变量与 .env 文件。"""

from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import quote_plus

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# 项目根目录（跨平台兼容 Windows 与 Linux）
PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    """MCP-MemGate 平台配置模型。"""

    model_config = SettingsConfigDict(
        env_file=str(PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # 应用基础配置
    app_name: str = Field(default="MCP-MemGate", description="应用名称")
    app_env: Literal["dev", "test", "prod"] = Field(default="dev", description="运行环境")
    app_host: str = Field(default="127.0.0.1", description="FastAPI 监听地址")
    app_port: int = Field(default=8000, description="FastAPI 监听端口")
    log_level: str = Field(default="INFO", description="日志级别")

    # FastMCP 网关配置
    mcp_host: str = Field(default="127.0.0.1", description="FastMCP 网关监听地址")
    mcp_port: int = Field(default=8001, description="FastMCP 网关监听端口")
    mcp_server_url: str = Field(
        default="http://127.0.0.1:8001/mcp",
        description="FastMCP Streamable HTTP 地址",
    )

    # 安全与接口暴露开关（生产可通过 .env 严格收紧）
    cors_allow_origins: str = Field(default="*", description="允许跨域来源，多个用英文逗号分隔")
    enable_docs: bool = Field(default=True, description="是否开启 Swagger/ReDoc 文档入口")
    enable_demo_accounts: bool = Field(default=True, description="是否暴露演示账号列表接口")
    login_rate_limit_per_min: int = Field(default=20, description="登录接口单源每分钟限流次数")
    chat_rate_limit_per_min: int = Field(default=30, description="对话接口单用户每分钟限流次数")

    # JWT 鉴权配置
    jwt_secret_key: str = Field(
        default="replace-with-a-strong-random-secret-key-in-production",
        description="JWT 签名密钥",
    )
    jwt_algorithm: str = Field(default="HS256", description="JWT 签名算法")
    jwt_expire_minutes: int = Field(default=240, description="JWT 过期时间（分钟）")

    # MySQL 8.0 异步连接配置
    mysql_host: str = Field(default="127.0.0.1", description="MySQL 主机地址")
    mysql_port: int = Field(default=3306, description="MySQL 端口")
    mysql_user: str = Field(default="root", description="MySQL 用户名")
    mysql_password: str = Field(default="", description="MySQL 密码")
    mysql_database: str = Field(default="mcp_memgate", description="MySQL 数据库名")
    mysql_pool_size: int = Field(default=10, description="数据库连接池大小")
    mysql_max_overflow: int = Field(default=20, description="连接池最大溢出数")

    # Redis 配置
    redis_url: str = Field(default="redis://127.0.0.1:6379/0", description="Redis 连接串")
    session_history_max_turns: int = Field(default=10, description="短期会话滑窗保留轮数")
    session_ttl_seconds: int = Field(default=7200, description="短期会话缓存过期秒数")
    session_lock_ttl_seconds: int = Field(default=30, description="会话防重入锁过期秒数")

    # Qdrant 向量库配置（支持本地嵌入式与独立二进制服务双模式，无需 Docker）
    qdrant_mode: Literal["local", "server"] = Field(
        default="local",
        description="Qdrant 运行模式：local（嵌入式目录）或 server（独立二进制服务）",
    )
    qdrant_local_path: str = Field(
        default="./data/qdrant",
        description="Qdrant 嵌入式本地存储目录",
    )
    qdrant_host: str = Field(default="127.0.0.1", description="Qdrant 服务模式主机")
    qdrant_port: int = Field(default=6333, description="Qdrant 服务模式端口")
    qdrant_collection: str = Field(default="memgate_memories", description="Qdrant 集合名称")

    # 大模型与 Embedding 配置（OpenAI 协议兼容）
    llm_base_url: str = Field(default="https://www.autodl.art/api/v1", description="LLM API 基地址")
    llm_api_key: str = Field(default="", description="LLM API Key")
    llm_model: str = Field(default="DeepSeek-V4.1-Flash", description="主对话与诊断模型")
    llm_extract_model: str = Field(default="DeepSeek-V4.1-Flash", description="经验抽取轻量模型")
    llm_timeout_seconds: int = Field(default=60, description="LLM 请求超时时间（秒）")

    embedding_base_url: str = Field(
        default="https://api.siliconflow.cn/v1",
        description="Embedding API 基地址",
    )
    embedding_api_key: str = Field(default="", description="Embedding API Key")
    embedding_model: str = Field(default="BAAI/bge-m3", description="Embedding 模型名称")
    embedding_dims: int = Field(default=1024, description="向量维度")

    # Agent 编排与审批默认参数
    agent_max_turns: int = Field(default=6, description="ReAct 单轮对话最大工具调用轮次")
    agent_token_budget: int = Field(default=6000, description="单次推理上下文 Token 预算")
    memory_top_k: int = Field(default=5, description="长期记忆召回条数上限")
    memory_score_threshold: float = Field(default=0.7, description="长期记忆相似度阈值")
    approval_expire_minutes: int = Field(default=120, description="高危审批单默认过期分钟数")
    approval_disallow_self_approve: bool = Field(
        default=True,
        description="是否禁止审批人自批自审本人发起的高危审批单（职责分离 SoD）",
    )

    @property
    def mysql_async_url(self) -> str:
        """生成 SQLAlchemy 异步连接串（aiomysql 驱动）。"""
        user = quote_plus(self.mysql_user)
        pwd = quote_plus(self.mysql_password)
        return (
            f"mysql+aiomysql://{user}:{pwd}@{self.mysql_host}:{self.mysql_port}"
            f"/{self.mysql_database}?charset=utf8mb4"
        )

    @property
    def qdrant_resolved_local_path(self) -> Path:
        """返回解析后的 Qdrant 嵌入式目录绝对路径。"""
        path = Path(self.qdrant_local_path)
        if not path.is_absolute():
            path = (PROJECT_ROOT / path).resolve()
        return path


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """获取缓存后的全局配置实例。"""
    return Settings()
