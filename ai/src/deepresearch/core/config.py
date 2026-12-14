"""应用配置。

使用 pydantic-settings 从环境变量或 `.env` 文件加载配置。
环境变量命名与 admin 服务（ruoyi-fastapi）保持同风格，便于 docker-compose 统一注入。
"""

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """应用配置。所有字段从 .env 读取，缺省值见默认。"""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
    )

    # 应用
    APP_NAME: str = "deepresearch-ai"
    DEBUG: bool = True

    # Postgres（P4 checkpoint 落库启用；P3 检索已改 ES 单引擎）
    POSTGRES_HOST: str = "127.0.0.1"
    POSTGRES_PORT: int = 5432
    POSTGRES_USER: str = "deepresearch"
    POSTGRES_PASSWORD: str = ""
    POSTGRES_DB: str = "deepresearch"

    # Redis（与 admin 共享实例，用独立 db 号隔离：admin 用 0，AI 用 1）
    REDIS_HOST: str = "127.0.0.1"
    REDIS_PORT: int = 6379
    REDIS_DB: int = 1
    REDIS_PASSWORD: str = ""

    # JWT：与 admin 共享同一密钥，用于校验 admin 签发的 token（集成阶段实现）
    JWT_SECRET_KEY: str = ""
    JWT_ALGORITHM: str = "HS512"

    # 研究参数（对应 Java 版 DeepResearchProperties，见架构文档 §9）
    MAX_ITERATIONS: int = 50  # 图执行最大迭代（反死循环兜底）
    MAX_STEP_NUM: int = 3  # 单计划最大步骤数
    RESEARCH_CONCURRENCY: int = 4  # researcher 并发上限（P3；对齐 Java 版 4 个 researcher，防限流）

    # MODEL（OpenAI 兼容端点，当前走千问 token-plan；base/key 只放 .env）
    LLM_API_KEY: str = ""
    LLM_API_BASE: str = ""
    LLM_API_VERSION: str = ""
    LLM_API_MODEL: str = ""

    MAX_PLAN_ITERATIONS: int = 3  # 计划迭代上限（PRD 6.1；原版默认 1，放宽支持多轮驳回）
    CHECKPOINT_DB: str = "checkpoints.sqlite"  # 检查点文件路径；空串 → MemorySaver（不落盘）

    # ES
    ES_URL: str = "http://127.0.0.1:9200"
    ES_INDEX: str = "kb_chunks"
    ES_TIMEOUT: int = 60  # 秒

    EMBEDDING_PROVIDER: str = "dashscope"
    EMBEDDING_API_BASE: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    EMBEDDING_API_MODEL: str = "qwen3.7-text-embedding-flash"
    EMBEDDING_API_KEY: str = ""  # 真实 key 只放 .env（已 gitignore），绝不进源码
    EMBEDDING_API_DIM: int = 1024  # （v4 默认 1024）

    KB_TOP_K: int = 5  # 检索时返回的 top-k 点数
    ENABLE_KB: bool = True  # KB 总开关（P4 决策闸：关闭 → 所有步骤跳过 KB 路）

    # IQS 联网搜索（P3 接真引擎）；真实 key 只放 .env（已 gitignore），绝不进源码
    IQS_API_KEY: str = ""
    IQS_API_URL: str = "https://cloud-iqs.aliyuncs.com/search/unified"
    IQS_ENGINE_TYPE: str = "Generic"  # Generic 标准版；CNLiteBasic 极速版更便宜
    IQS_NUM_RESULTS: int = 5
    IQS_TIMEOUT: int = 10

    SEARCH_WEIGHT_THRESHOLD: float = 0.0

    REFLECTION_MAX_ATTEMPTS: int = 2  # 步骤级反思补检索次数上限（对照原版 reflection.max-attempts）

    MAX_QUALITY_ROUNDS: int = 3  # 报告级质检补研轮次上限（到顶强制放行，防死循环）


settings = Settings()
