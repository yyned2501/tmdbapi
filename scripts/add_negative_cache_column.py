"""
为 api_cache 表添加 is_negative 字段（负缓存支持）。

用法:
    python scripts/add_negative_cache_column.py

或手动执行:
    ALTER TABLE api_cache ADD COLUMN is_negative BOOLEAN NOT NULL DEFAULT FALSE;
    CREATE INDEX ix_api_cache_is_negative ON api_cache (is_negative);
"""
import sys
import os

# 确保能导入项目模块
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import text

from core.database import engine


async def migrate():
    async with engine.begin() as conn:
        # 先检查字段是否已存在
        result = await conn.execute(
            text("SELECT column_name FROM information_schema.columns "
            "WHERE table_name='api_cache' AND column_name='is_negative'")
        )
        if result.scalar_one_or_none():
            print("字段 is_negative 已存在，跳过迁移。")
            return

        await conn.execute(
            text("ALTER TABLE api_cache "
            "ADD COLUMN is_negative BOOLEAN NOT NULL DEFAULT FALSE")
        )
        await conn.execute(
            text("CREATE INDEX IF NOT EXISTS ix_api_cache_is_negative ON api_cache (is_negative)")
        )
        print("迁移完成: api_cache 表已添加 is_negative 字段。")


if __name__ == "__main__":
    import asyncio
    asyncio.run(migrate())