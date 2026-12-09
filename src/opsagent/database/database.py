"""项目数据库连接配置。

OPSAGENT_DATABASE_URL 示例
mysql+pymysql://root:password@127.0.0.1:3306/opsagent?charset=utf8mb4
"""

import os
from functools import lru_cache

from dotenv import load_dotenv
from sqlalchemy import Engine, create_engine


@lru_cache(maxsize=1)
def get_engine() -> Engine:
    """按需创建并复用 MySQL 连接池。"""
    load_dotenv()
    database_url = os.getenv("OPSAGENT_DATABASE_URL")
    if not database_url:
        raise RuntimeError("请配置 OPSAGENT_DATABASE_URL")

    return create_engine(
        database_url,
        pool_pre_ping=True,
        pool_recycle=3600,
        hide_parameters=True,
    )
