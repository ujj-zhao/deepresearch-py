"""LLM 工厂：按 models.json 注册表实例化 OpenAI 兼容客户端。

langchain-openai 1.x 的正确用法：`ChatOpenAI(model=..., base_url=..., api_key=...)`。
base_url / key 全部来自 .env（当前走千问 token-plan 代理），无缺省端点、无 key 回退——
"缺 key 静默回退别家"曾把 DeepSeek key 发去别的端点报误导性 401，改为缺配置直接报错。
"""

from functools import lru_cache

from langchain_openai import ChatOpenAI

from .config import settings
from .models import load_model_registry


@lru_cache
def get_model(name: str) -> ChatOpenAI:
    """按注册表名称获取 LLM 实例。

    :param name: models.json 中的模型名称（如 planner / researcher / reporter）
    :return: 配置好的 ChatOpenAI 实例
    """
    if not settings.LLM_API_KEY or not settings.LLM_API_BASE:
        raise RuntimeError("LLM_API_KEY / LLM_API_BASE 未配置：检查 ai/.env 后重启服务")
    models = load_model_registry()
    spec = models[name]
    extra = (
        {"extra_body": {"enable_thinking": spec.enable_thinking}}
        if spec.enable_thinking is not None
        else {}
    )
    return ChatOpenAI(
        model=spec.model_name,
        api_key=settings.LLM_API_KEY,
        base_url=settings.LLM_API_BASE,
        temperature=spec.temperature,
        **extra,
    )
