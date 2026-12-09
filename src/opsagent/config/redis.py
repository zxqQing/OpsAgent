
"""Redis 会话存储连接配置。"""

import os
from functools import lru_cache

from dotenv import load_dotenv
from redis.asyncio import Redis


@lru_cache(maxsize=1)
def get_redis_client() -> Redis:
    """按需创建并复用 Redis 客户端及连接池。"""
    load_dotenv()
    redis_url = os.getenv("OPSAGENT_REDIS_URL")
    if not redis_url:
        raise RuntimeError("请配置 OPSAGENT_REDIS_URL")

    return Redis.from_url(redis_url, decode_responses=True)
