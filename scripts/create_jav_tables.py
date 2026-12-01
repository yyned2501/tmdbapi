"""幂等创建 JAV 番号映射表（spec §8）。

应用启动时的 `Base.metadata.create_all` 也会建这两张表；本脚本用于
显式迁移 / 排查，不依赖 ORM，可重复执行。

用法：
    .venv/bin/python -m scripts.create_jav_tables
"""
from __future__ import annotations

import asyncio

from sqlalchemy import text

from core.database import engine
from core.logger import logger

DDL_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS jav_prefix (
        prefix      TEXT     PRIMARY KEY,
        base        BIGINT   NOT NULL UNIQUE,
        next_seq    INTEGER  NOT NULL DEFAULT 1,
        created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS jav_number (
        number      TEXT     PRIMARY KEY,
        tmdb_id     BIGINT   NOT NULL UNIQUE,
        provider    TEXT,
        provider_id TEXT,
        cover_url   TEXT,
        created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_jav_number_tmdb_id ON jav_number(tmdb_id)
    """,
]


async def create_tables() -> None:
    """执行幂等 DDL。"""
    async with engine.begin() as conn:
        for statement in DDL_STATEMENTS:
            await conn.execute(text(statement))
    logger.info("JAV 映射表已就绪: jav_prefix / jav_number")


if __name__ == "__main__":
    asyncio.run(create_tables())
