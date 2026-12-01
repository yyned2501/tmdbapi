"""JAV 番号 → 整数 tmdb_id 的前缀分块分配与反查（幂等）。

规则（spec §3.2）：
- 号段从 `id_segment_start`（默认 1e8）起，每个前缀一块 `id_segment_size`（默认 1e6）
- 段内按 `next_seq` 单调自增，`tmdb_id = base + seq`
- 首次命中才写 `jav_number`，`ON CONFLICT DO NOTHING` 后重查，保证同一番号永远同一 id
- 段满时自动扩段并打 WARN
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


def segment_start() -> int:
    """号段起点（测试可替换）。"""
    return int(jav_settings_mod.jav_settings().id_segment_start)


def segment_size() -> int:
    """单前缀块大小（测试可替换）。"""
    return int(jav_settings_mod.jav_settings().id_segment_size)


def prefix_of(number: str) -> str:
    """提取番号前缀：`SSIS-001`→`SSIS`、`259LUXU-1872`→`259LUXU`。"""
    match = _PREFIX_RE.match((number or "").strip().upper())
    if match:
        return match.group(0)
    return (number or "").strip().upper()[:8] or "UNKNOWN"


async def get_by_number(db: AsyncSession, number: str) -> Optional[JavNumber]:
    """按番号反查映射。"""
    stmt = select(JavNumber).where(JavNumber.number == number)
    return (await db.execute(stmt)).scalar_one_or_none()


async def get_by_tmdb_id(db: AsyncSession, tmdb_id: int) -> Optional[JavNumber]:
    """按分配给 SA 的整数 id 反查映射（走 idx_jav_number_tmdb_id）。"""
    stmt = select(JavNumber).where(JavNumber.tmdb_id == int(tmdb_id))
    return (await db.execute(stmt)).scalar_one_or_none()


async def _next_free_base(db: AsyncSession) -> int:
    """取全局下一个空闲号段起点（单调递增，由唯一约束兜底）。

    块 `base` 占用 id `(base, base+size]`，所以下一块起点是 `base+size`；
    再与已分配最大 id 取大，防止改小 `id_segment_size` 后回退重叠。
    """
    current = (await db.execute(select(func.max(JavPrefix.base)))).scalar()
    size = segment_size()
    base = segment_start() if current is None else int(current) + size

    max_id = (await db.execute(select(func.max(JavNumber.tmdb_id)))).scalar()
    if max_id is not None and int(max_id) > base:
        base = int(max_id) + 1
    return base


async def _reserve_seq(db: AsyncSession, prefix: str) -> Tuple[int, int]:
    """为前缀预留一个段内序号，返回 (base, seq)。"""
    for _ in range(_MAX_RETRY):
        row = (
            await db.execute(select(JavPrefix).where(JavPrefix.prefix == prefix))
        ).scalar_one_or_none()

        if row is None:
            base = await _next_free_base(db)
            stmt = (
                pg_insert(JavPrefix)
                .values(prefix=prefix, base=base, next_seq=2)  # seq 1 本次即消耗
                .on_conflict_do_nothing(index_elements=["prefix"])
            )
            try:
                result = await db.execute(stmt)
                await db.commit()
            except IntegrityError:
                await db.rollback()
                continue
            if result.rowcount:
                logger.info(f"JAV 号段已注册: prefix={prefix} base={base}")
                return base, 1
            continue

        current_base = int(row.base)
        current_seq = int(row.next_seq)

        if current_seq > segment_size():
            new_base = await _next_free_base(db)
            stmt = (
                update(JavPrefix)
                .where(JavPrefix.prefix == prefix, JavPrefix.base == current_base)
                .values(base=new_base, next_seq=2)
            )
            try:
                result = await db.execute(stmt)
                await db.commit()
            except IntegrityError:
                await db.rollback()
                continue
            if result.rowcount:
                logger.warning(
                    f"JAV 号段已用满，自动扩段: prefix={prefix} "
                    f"old_base={current_base} new_base={new_base} segment_size={segment_size()}"
                )
                return new_base, 1
            continue

        stmt = (
            update(JavPrefix)
            .where(JavPrefix.prefix == prefix, JavPrefix.next_seq == current_seq)
            .values(next_seq=current_seq + 1)
        )
        result = await db.execute(stmt)
        await db.commit()
        if result.rowcount:
            return current_base, current_seq

    raise RuntimeError(f"JAV 号段分配失败（重试超限）: prefix={prefix}")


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
    """为番号分配（或取回）整数 id，幂等。"""
    for _ in range(_MAX_RETRY):
        existing = await get_by_number(db, number)
        if existing is not None:
            await _backfill(db, existing, provider, provider_id, cover_url)
            return int(existing.tmdb_id)

        base, seq = await _reserve_seq(db, prefix_of(number))
        tmdb_id = base + seq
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
        try:
            result = await db.execute(stmt)
            await db.commit()
        except IntegrityError:
            await db.rollback()
            continue
        if result.rowcount:
            logger.info(
                f"JAV 映射已分配: number={number} tmdb_id={tmdb_id} provider={provider}"
            )
            return tmdb_id

    raise RuntimeError(f"JAV 映射分配失败（重试超限）: number={number}")


__all__ = [
    "allocate",
    "get_by_number",
    "get_by_tmdb_id",
    "prefix_of",
    "segment_size",
    "segment_start",
]
