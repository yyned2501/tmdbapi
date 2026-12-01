"""清理 v3 判据造成的 JAV 误刮映射（spec §12.2，幂等）。

v3 的 `is_number_like()` 允许纯数字，而 JavBus 番号空间存在 `1917`/`2025`/…
这类条目，`match_item()` 的严格相等把它们当成了番号，于是正常电影
《1917》被写成 `jav_number: 1917 -> 106000001`。

本脚本只删**明确清单**里的行，不按「纯数字」批量删——将来若真出现合法
纯数字条目，清理逻辑也不会误伤。重复执行无副作用。

用法：
    .venv/bin/python -m scripts.clean_jav_false_positives            # 执行
    .venv/bin/python -m scripts.clean_jav_false_positives --dry-run  # 只看不删
"""
from __future__ import annotations

import argparse
import asyncio
from typing import Dict, List

from sqlalchemy import text

from core.database import engine
from core.logger import logger

# 明确清单：v3 期间实测被误刮成 JAV 的纯数字影视名（spec §12.2）
POLLUTED_NUMBERS: List[str] = ["1917", "2025", "1984", "2001", "2046"]


async def _counts(conn) -> Dict[str, int]:
    """返回两张表当前行数，用于清理前后对比。"""
    number_rows = (await conn.execute(text("SELECT count(*) FROM jav_number"))).scalar()
    prefix_rows = (await conn.execute(text("SELECT count(*) FROM jav_prefix"))).scalar()
    return {"jav_number": int(number_rows or 0), "jav_prefix": int(prefix_rows or 0)}


async def clean(dry_run: bool = False) -> None:
    """按固定清单删除污染映射，打印前后行数与剩余番号。"""
    async with engine.begin() as conn:
        before = await _counts(conn)
        logger.info(f"清理前: {before}")

        rows = (
            await conn.execute(
                text(
                    "SELECT number, tmdb_id FROM jav_number "
                    "WHERE number = ANY(:numbers) ORDER BY tmdb_id"
                ),
                {"numbers": POLLUTED_NUMBERS},
            )
        ).all()
        logger.info(f"命中待清理 jav_number: {[(r[0], int(r[1])) for r in rows]}")

        if dry_run:
            logger.info("dry-run：不执行删除")
        else:
            number_result = await conn.execute(
                text("DELETE FROM jav_number WHERE number = ANY(:numbers)"),
                {"numbers": POLLUTED_NUMBERS},
            )
            prefix_result = await conn.execute(
                text("DELETE FROM jav_prefix WHERE prefix = ANY(:prefixes)"),
                {"prefixes": POLLUTED_NUMBERS},
            )
            logger.info(
                f"已删除 jav_number={number_result.rowcount} 行 "
                f"jav_prefix={prefix_result.rowcount} 行"
            )

        after = await _counts(conn)
        remaining = (
            await conn.execute(text("SELECT number FROM jav_number ORDER BY tmdb_id"))
        ).scalars().all()

    logger.info(f"清理后: {after}")
    logger.info(f"jav_number 剩余番号: {list(remaining)}")


def main() -> None:
    """命令行入口。"""
    parser = argparse.ArgumentParser(description="清理 JAV 误刮映射（幂等）")
    parser.add_argument("--dry-run", action="store_true", help="只打印命中行，不删除")
    args = parser.parse_args()
    asyncio.run(clean(dry_run=args.dry_run))


if __name__ == "__main__":
    main()
