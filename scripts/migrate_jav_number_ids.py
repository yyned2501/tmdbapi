"""把已有 `jav_number.tmdb_id` 迁移到 v5 纯函数规则（spec §3.2，幂等）。

v5 规则：`id = int(f"{block}{digits.zfill(6)}")`。旧实现是「号段 base + next_seq
自增」，`ABP-477` 被分到 `101000001`（序号 1，跟 477 无关）。

本脚本按**固定清单**逐条改，不批量盲算：块号取 `jav_prefix.block`（权威），
数字部分按番号拼接补零。重跑无副作用。

用法：
    .venv/bin/python -m scripts.migrate_jav_number_ids            # 执行
    .venv/bin/python -m scripts.migrate_jav_number_ids --dry-run  # 只看不算
"""
from __future__ import annotations

import argparse
import asyncio
from typing import Dict, List, Tuple

from sqlalchemy import text

from core.database import engine
from core.logger import logger
from modules.scrapers.jav.id_map import digits_of, make_id, prefix_of

# (番号, 期望块号, 期望新 id)；期望值是断言用，实际块号仍以 jav_prefix 为准
EXPECTED: List[Tuple[str, int, int]] = [
    ("SSIS-001", 100, 100_000_001),
    ("SSIS-002", 100, 100_000_002),
    ("ABP-477", 101, 101_000_477),
    ("FFT-036", 102, 102_000_036),
    ("MYWIFE-4802496", 103, 1_034_802_496),
    ("START-548", 104, 104_000_548),
    ("AARM-335", 105, 105_000_335),
]


async def migrate(dry_run: bool = False) -> None:
    """按清单更新 tmdb_id，打印前后对照。"""
    async with engine.begin() as conn:
        blocks: Dict[str, int] = {
            str(row[0]): int(row[1])
            for row in (
                await conn.execute(text("SELECT prefix, block FROM jav_prefix"))
            ).all()
        }
        logger.info(f"jav_prefix 块号: {blocks}")

        before = (
            await conn.execute(
                text("SELECT number, tmdb_id FROM jav_number ORDER BY tmdb_id")
            )
        ).all()
        logger.info(f"迁移前: {[(r[0], int(r[1])) for r in before]}")

        for number, expected_block, expected_id in EXPECTED:
            prefix = prefix_of(number)
            block = blocks.get(prefix)
            if block is None:
                logger.warning(f"前缀未注册，跳过: number={number} prefix={prefix}")
                continue
            if block != expected_block:
                raise RuntimeError(
                    f"块号与清单不符，拒绝迁移: number={number} "
                    f"prefix={prefix} db_block={block} expected={expected_block}"
                )
            new_id = make_id(block, digits_of(number))
            if new_id != expected_id:
                raise RuntimeError(
                    f"id 与公式期望不符，拒绝迁移: number={number} "
                    f"computed={new_id} expected={expected_id}"
                )
            if dry_run:
                logger.info(f"[dry-run] {number}: -> {new_id}")
                continue
            result = await conn.execute(
                text(
                    "UPDATE jav_number SET tmdb_id = :new_id "
                    "WHERE number = :number AND tmdb_id <> :new_id"
                ),
                {"new_id": new_id, "number": number},
            )
            logger.info(f"{number}: -> {new_id} (updated={result.rowcount})")

        after = (
            await conn.execute(
                text(
                    "SELECT number, tmdb_id FROM jav_number "
                    "ORDER BY tmdb_id"
                )
            )
        ).all()

        # 旧缓存里嵌着旧 id（`/jav/<id>/poster.jpg`），不清理会继续吐过期 id
        if dry_run:
            stale = (
                await conn.execute(
                    text(
                        "SELECT count(*) FROM api_cache "
                        "WHERE response_data::text LIKE '%\"/jav/%'"
                    )
                )
            ).scalar()
            logger.info(f"[dry-run] 待清除的 JAV 缓存行: {int(stale or 0)}")
        else:
            purged = await conn.execute(
                text(
                    "DELETE FROM api_cache "
                    "WHERE response_data::text LIKE '%\"/jav/%'"
                )
            )
            logger.info(f"已清除内嵌旧 id 的 JAV 缓存行: {purged.rowcount}")

    logger.info(f"迁移后: {[(r[0], int(r[1])) for r in after]}")


def main() -> None:
    """命令行入口。"""
    parser = argparse.ArgumentParser(description="迁移 jav_number id 到 v5 规则（幂等）")
    parser.add_argument("--dry-run", action="store_true", help="只打印新 id，不写库")
    args = parser.parse_args()
    asyncio.run(migrate(dry_run=args.dry_run))


if __name__ == "__main__":
    main()
