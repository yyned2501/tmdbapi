"""幂等创建 / 收敛 JAV 番号映射表（spec §3.2 v5 / §8）。

应用启动时的 `Base.metadata.create_all` 只会建缺失的表，不会改已有列；
本脚本负责把线上表收敛到 v5 结构（新增 `jav_prefix.block`、`jav_number.tmdb_id`
由唯一改为普通索引），不依赖 ORM，可重复执行。

用法：
    .venv/bin/python -m scripts.create_jav_tables
"""
from __future__ import annotations

import asyncio

from sqlalchemy import text

from core.database import engine
from core.logger import logger

DDL_STATEMENTS = [
    # 新库：直接按 v5 结构建表
    """
    CREATE TABLE IF NOT EXISTS jav_prefix (
        prefix      TEXT     PRIMARY KEY,
        block       INTEGER  NOT NULL,
        base        BIGINT   NOT NULL UNIQUE,
        next_seq    INTEGER  NOT NULL DEFAULT 1,
        created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS jav_number (
        number      TEXT     PRIMARY KEY,
        tmdb_id     BIGINT   NOT NULL,
        provider    TEXT,
        provider_id TEXT,
        cover_url   TEXT,
        created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    # 老库收敛：补 block 列并从 base 反算（base = block * 1e6）
    "ALTER TABLE jav_prefix ADD COLUMN IF NOT EXISTS block INTEGER",
    "UPDATE jav_prefix SET block = (base / 1000000) WHERE block IS NULL",
    "ALTER TABLE jav_prefix ALTER COLUMN block SET NOT NULL",
    """
    DO $$
    BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM pg_constraint WHERE conname = 'jav_prefix_block_key'
        ) THEN
            ALTER TABLE jav_prefix ADD CONSTRAINT jav_prefix_block_key UNIQUE (block);
        END IF;
    END $$
    """,
    # 同一 id 可能对应多种写法（ABP-447 / ABP-0447），tmdb_id 不能唯一
    "DROP INDEX IF EXISTS idx_jav_number_tmdb_id",
    "ALTER TABLE jav_number DROP CONSTRAINT IF EXISTS jav_number_tmdb_id_key",
    "CREATE INDEX IF NOT EXISTS idx_jav_number_tmdb_id ON jav_number(tmdb_id)",
]


async def create_tables() -> None:
    """执行幂等 DDL。"""
    async with engine.begin() as conn:
        for statement in DDL_STATEMENTS:
            await conn.execute(text(statement))
    logger.info("JAV 映射表已就绪: jav_prefix(block) / jav_number(tmdb_id 普通索引)")


if __name__ == "__main__":
    asyncio.run(create_tables())
