"""JAV 番号 → 整数 tmdb_id 的纯函数分配与反查（spec §3.2 v5，幂等）。

规则：
- `id = int(f"{block}{digits.zfill(6)}")`，`block` 是前缀的 3 位块号（`100` 起自增）
- `digits` 是番号里所有数字字符拼接；不足 6 位左补零，超过 6 位原样保留（不截断）
- id 只由 `(块号, 数字)` 决定，**没有自增序号**：同一番号重复调用必然同一 id
- `jav_number` 只做记录 + 反查（`tmdb_id` 普通索引、可非唯一），
  写入用 `INSERT ... ON CONFLICT DO NOTHING`（无竞争）
- 不同写法（`ABP-447` / `ABP-0447`）会算出同一个 id，故 `tmdb_id` **不能唯一**；
  反查取最早写入的那一行
"""
from __future__ import annotations

import re
from typing import Optional, Tuple

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core.logger import logger
from modules.jav.models import JavNumber, JavPrefix
from modules.scrapers.jav import settings as jav_settings_mod

_MAX_RETRY = 5
_PREFIX_RE = re.compile(r"^[A-Z0-9]+")
_ASCII_DIGITS = "0123456789"

# 块号起点与块宽：`base` 仍是「号段起点」= block * BLOCK_WIDTH（历史列，保留兼容）
BLOCK_START = 100
BLOCK_WIDTH = 1_000_000
# 数字部分左补零位数；超过该位数不补不截（spec §3.2）
DIGIT_WIDTH = 6


def segment_start() -> int:
    """号段起点（测试可替换）。"""
    return int(jav_settings_mod.jav_settings().id_segment_start)


def segment_size() -> int:
    """单前缀块宽（历史配置项，id 分配已不依赖它）。"""
    return int(jav_settings_mod.jav_settings().id_segment_size)


def prefix_of(number: str) -> str:
    """提取番号前缀：`SSIS-001`→`SSIS`、`259LUXU-1872`→`259LUXU`。"""
    match = _PREFIX_RE.match((number or "").strip().upper())
    if match:
        return match.group(0)
    return (number or "").strip().upper()[:8] or "UNKNOWN"


def digits_of(number: str) -> str:
    """拼接番号里的所有数字字符：`259LUXU-1872`→`2591872`。

    只认 ASCII 数字，避免全角数字等 unicode 变体带来的歧义。
    """
    return "".join(ch for ch in (number or "") if ch in _ASCII_DIGITS)


def make_id(block: int, digits: str) -> int:
    """`id = int(f"{block}{digits.zfill(6)}")` —— 一行覆盖 6 位内与超长两种分支。"""
    return int(f"{block}{digits.zfill(DIGIT_WIDTH)}")


async def get_by_number(db: AsyncSession, number: str) -> Optional[JavNumber]:
    """按番号反查映射。"""
    stmt = select(JavNumber).where(JavNumber.number == number)
    return (await db.execute(stmt)).scalar_one_or_none()


async def get_by_tmdb_id(db: AsyncSession, tmdb_id: int) -> Optional[JavNumber]:
    """按分配给 SA 的整数 id 反查映射（走 idx_jav_number_tmdb_id）。

    同一 id 可能对应多种写法（`ABP-447` / `ABP-0447`），取最早写入的一行。
    """
    stmt = (
        select(JavNumber)
        .where(JavNumber.tmdb_id == int(tmdb_id))
        .order_by(JavNumber.created_at, JavNumber.number)
        .limit(1)
    )
    return (await db.execute(stmt)).scalars().first()


async def get_block(db: AsyncSession, prefix: str) -> int:
    """取前缀的块号；首次出现时自增分配（`106`、`107`…），并发安全。

    块号由 `jav_prefix.block` 唯一约束兜底：两个新前缀同时插入时，
    落败的一方拿到 `rowcount == 0` 后重算，不会共用同一个块号。
    """
    for _ in range(_MAX_RETRY):
        row = (
            await db.execute(select(JavPrefix).where(JavPrefix.prefix == prefix))
        ).scalar_one_or_none()
        if row is not None:
            return int(row.block)

        current = (await db.execute(select(func.max(JavPrefix.block)))).scalar()
        block = BLOCK_START if current is None else int(current) + 1
        stmt = (
            pg_insert(JavPrefix)
            .values(prefix=prefix, block=block, base=block * BLOCK_WIDTH)
            .on_conflict_do_nothing()
        )
        try:
            result = await db.execute(stmt)
            await db.commit()
        except IntegrityError:
            await db.rollback()
            continue
        if result.rowcount:
            logger.info(f"JAV 块号已分配: prefix={prefix} block={block}")
            return block

    raise RuntimeError(f"JAV 块号分配失败（重试超限）: prefix={prefix}")


async def _backfill(db: AsyncSession, row: JavNumber, provider, provider_id, cover_url) -> None:
    """补齐历史行缺失的 metatube 信息（图片路由依赖 cover_url）。"""
    if row.cover_url and row.provider_id:
        return
    if not (provider and provider_id and cover_url):
        return
    stmt = (
        update(JavNumber)
        .where(JavNumber.number == row.number, JavNumber.cover_url.is_(None))
        .values(provider=provider, provider_id=provider_id, cover_url=cover_url)
    )
    await db.execute(stmt)
    await db.commit()


async def allocate(
    db: AsyncSession,
    *,
    number: str,
    provider: Optional[str] = None,
    provider_id: Optional[str] = None,
    cover_url: Optional[str] = None,
) -> int:
    """为番号分配（或取回）整数 id，幂等。

    id 是 `(块号, 数字)` 的纯函数，所以**不需要先查表再自增**；
    `jav_number` 只是记录与反查用，撞号由 `ON CONFLICT DO NOTHING` 吞掉。
    """
    prefix = prefix_of(number)
    block = await get_block(db, prefix)
    tmdb_id = make_id(block, digits_of(number))

    stmt = (
        pg_insert(JavNumber)
        .values(
            number=number,
            tmdb_id=tmdb_id,
            provider=provider,
            provider_id=provider_id,
            cover_url=cover_url,
        )
        .on_conflict_do_nothing(index_elements=["number"])
    )
    for _ in range(_MAX_RETRY):
        try:
            result = await db.execute(stmt)
            await db.commit()
        except IntegrityError:
            await db.rollback()
            continue
        if result.rowcount:
            logger.info(
                f"JAV 映射已分配: number={number} tmdb_id={tmdb_id} "
                f"prefix={prefix} block={block} provider={provider}"
            )
        break

    row = await get_by_number(db, number)
    if row is None:
        raise RuntimeError(f"JAV 映射写入后仍查不到: number={number}")
    await _backfill(db, row, provider, provider_id, cover_url)
    return int(row.tmdb_id)


__all__ = [
    "BLOCK_START",
    "BLOCK_WIDTH",
    "DIGIT_WIDTH",
    "allocate",
    "digits_of",
    "get_block",
    "get_by_number",
    "get_by_tmdb_id",
    "make_id",
    "prefix_of",
    "segment_size",
    "segment_start",
]
