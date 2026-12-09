"""OpsAgent 使用的智谱对话模型。"""

import os

from dotenv import load_dotenv
from langchain_openai import ChatOpenAI
from pydantic import SecretStr


load_dotenv()


def get_model() -> ChatOpenAI:
    """通过智谱的 OpenAI 兼容接口创建共享模型。"""
    api_key = os.getenv("ZHIPU_API_KEY")
    if not api_key:
        raise RuntimeError("请先配置 ZHIPU_API_KEY")

    return ChatOpenAI(
        model=os.getenv("ZHIPU_MODEL", "glm-5.3-flash"),
        base_url=os.getenv("ZHIPU_BASE_URL", "https://open.bigmodel.cn/api/paas/v4"),
        api_key=SecretStr(api_key),
    )


