"""JAV 番号 → id 的纯函数分配测试（spec §3.2 v5）。

纯函数部分不依赖数据库；DB 部分在独立 `jav_test_<pid>` schema 内建表，
数据库不可达时自动跳过，不触碰线上 `jav_number` / `jav_prefix` 数据。
"""
from __future__ import annotations

import asyncio
import os
from typing import Any, Coroutine, Dict

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from core.config import config
from core.database import Base
from modules.jav.models import JavNumber, JavPrefix
from modules.scrapers.jav import id_map

SCHEMA = f"jav_test_{os.getpid()}"

# 线上已存在的块号（spec §3.2 表格），用于需要固定块号的断言
REAL_BLOCKS: Dict[str, int] = {
    "SSIS": 100,
    "ABP": 101,
    "FFT": 102,
    "MYWIFE": 103,
    "START": 104,
    "AARM": 105,
}


def _run(coro: Coroutine[Any, Any, Any]) -> Any:
    return asyncio.run(coro)


@pytest.fixture(scope="module")
def engine():
    """在独立 schema 内建表，模块结束后删除。"""
    eng = create_async_engine(
        config.database.url,
        connect_args={"server_settings": {"search_path": SCHEMA}},
        poolclass=NullPool,  # 每个用例独立事件循环，禁止跨循环复用连接
    )

    async def _setup() -> None:
        async with eng.begin() as conn:
            await conn.execute(text(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}"))
        async with eng.begin() as conn:
            await conn.run_sync(
                lambda sync_conn: Base.metadata.create_all(
                    sync_conn, tables=[JavPrefix.__table__, JavNumber.__table__]
                )
            )

    try:
        _run(_setup())
    except Exception as exc:  # pragma: no cover - 环境缺数据库时跳过
        pytest.skip(f"PostgreSQL 不可用，跳过映射表测试: {type(exc).__name__}: {exc}")

    yield eng

    async def _teardown() -> None:
        async with eng.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE"))
        await eng.dispose()

    try:
        _run(_teardown())
    except Exception:  # pragma: no cover
        pass


@pytest.fixture()
def session(engine):
    """每个用例前清空表，避免相互干扰。"""

    async def _clean() -> None:
        async with engine.begin() as conn:
            await conn.execute(text("TRUNCATE jav_prefix, jav_number"))

    _run(_clean())
    return async_sessionmaker(engine, expire_on_commit=False)


def _allocate(session_factory, number: str, **kwargs) -> int:
    async def _scenario() -> int:
        async with session_factory() as db:
            return await id_map.allocate(db, number=number, **kwargs)

    return _run(_scenario())


def _block_of(session_factory, prefix: str) -> int:
    async def _scenario() -> int:
        async with session_factory() as db:
            value = (
                await db.execute(
                    text("SELECT block FROM jav_prefix WHERE prefix = :p"), {"p": prefix}
                )
            ).scalar()
            return int(value)

    return _run(_scenario())


def _seed_blocks(session_factory, blocks: Dict[str, int]) -> None:
    """预置块号（模拟线上已有 100~105 的状态）。"""

    async def _scenario() -> None:
        async with session_factory() as db:
            for prefix, block in blocks.items():
                db.add(JavPrefix(prefix=prefix, block=block, base=block * 1_000_000))
            await db.commit()

    _run(_scenario())


def _number_rows(session_factory) -> list[tuple[str, int]]:
    async def _scenario():
        async with session_factory() as db:
            rows = (
                await db.execute(text("SELECT number, tmdb_id FROM jav_number ORDER BY tmdb_id"))
            ).all()
            return [(str(r[0]), int(r[1])) for r in rows]

    return _run(_scenario())


class TestPureFunctions:
    """前缀 / 数字提取 / id 公式（零 IO）。"""

    @pytest.mark.parametrize(
        ("number", "expected"),
        [
            ("SSIS-001", "SSIS"),
            ("259LUXU-1872", "259LUXU"),
            ("10MUSUME-032026-01", "10MUSUME"),
            ("MYWIFE-4802496", "MYWIFE"),
            ("ssis-001", "SSIS"),
        ],
    )
    def test_prefix_of(self, number: str, expected: str) -> None:
        assert id_map.prefix_of(number) == expected

    @pytest.mark.parametrize(
        ("number", "expected"),
        [
            ("SSIS-001", "001"),
            ("ABP-477", "477"),
            ("ABP-0447", "0447"),
            ("259LUXU-1872", "2591872"),
            ("10MUSUME-032026-01", "1003202601"),
            ("MYWIFE-4802496", "4802496"),
        ],
    )
    def test_digits_of(self, number: str, expected: str) -> None:
        assert id_map.digits_of(number) == expected

    @pytest.mark.parametrize(
        ("block", "digits", "expected"),
        [
            (100, "001", 100_000_001),
            (101, "477", 101_000_477),  # ABP-477：数字 477，不是 447
            (102, "036", 102_000_036),
            (103, "4802496", 1_034_802_496),  # 7 位不截断
            (104, "548", 104_000_548),
            (105, "335", 105_000_335),
            (106, "1003202601", 1_061_003_202_601),  # 10 位不截断
        ],
    )
    def test_make_id(self, block: int, digits: str, expected: int) -> None:
        assert id_map.make_id(block, digits) == expected

    def test_make_id_is_pure(self) -> None:
        """同一 (块号, 数字) 调 100 次永远同一个值。"""
        values = {id_map.make_id(101, "477") for _ in range(100)}
        assert values == {101_000_477}


class TestAllocation:
    """块号分配、id 计算与反查（真实 PostgreSQL）。"""

    def test_migrated_expectations(self, session) -> None:
        """线上 7 条番号的期望 id（块号按首次出现顺序 100~105）。"""
        assert _allocate(session, "SSIS-001") == 100_000_001
        assert _allocate(session, "SSIS-002") == 100_000_002
        assert _allocate(session, "ABP-477") == 101_000_477
        assert _allocate(session, "FFT-036") == 102_000_036
        assert _allocate(session, "MYWIFE-4802496") == 1_034_802_496
        assert _allocate(session, "START-548") == 104_000_548
        assert _allocate(session, "AARM-335") == 105_000_335

    def test_allocate_idempotent_100_calls(self, session) -> None:
        first = _allocate(session, "ABP-477", provider="FANZA", provider_id="118abp477")
        for _ in range(99):
            assert _allocate(session, "ABP-477") == first
        assert _number_rows(session) == [("ABP-477", first)]

    def test_allocate_does_not_consume_sequence(self, session) -> None:
        """分配顺序不影响 id：先 ABP-477 再 ABP-478，编号来自番号本身。"""
        _seed_blocks(session, REAL_BLOCKS)
        assert _allocate(session, "ABP-477") == 101_000_477
        assert _allocate(session, "ABP-478") == 101_000_478

    def test_cross_prefix_no_collision(self, session) -> None:
        _seed_blocks(session, REAL_BLOCKS)
        abp = _allocate(session, "ABP-447")
        aarm = _allocate(session, "AARM-447")
        assert abp == 101_000_447
        assert aarm == 105_000_447
        assert abp != aarm

    def test_same_digits_different_format_same_id(self, session) -> None:
        """`ABP-447` 与 `ABP-0447` 归一后同 id（原始字符串不可互推）。"""
        _seed_blocks(session, REAL_BLOCKS)
        plain = _allocate(session, "ABP-447")
        padded = _allocate(session, "ABP-0447")
        assert plain == padded == 101_000_447
        # 两条写法各自留痕，反查取最早写入的一行
        assert [row[0] for row in _number_rows(session)] == ["ABP-447", "ABP-0447"]

    def test_long_digits_not_truncated(self, session) -> None:
        _seed_blocks(session, REAL_BLOCKS)
        seven = _allocate(session, "MYWIFE-4802496")
        ten = _allocate(session, "10MUSUME-032026-01")
        mywife_block = _block_of(session, "MYWIFE")
        musume_block = _block_of(session, "10MUSUME")
        assert seven == 1_034_802_496 == id_map.make_id(mywife_block, "4802496")
        assert str(seven).endswith("4802496") and len(str(seven)) == 10
        assert ten == id_map.make_id(musume_block, "1003202601")
        assert musume_block == 106
        assert str(ten) == "1061003202601"

    def test_reverse_lookup(self, session) -> None:
        tmdb_id = _allocate(
            session,
            "SSIS-001",
            provider="FANZA",
            provider_id="ssis00001",
            cover_url="https://example.com/a.jpg",
        )

        async def _scenario():
            async with session() as db:
                return await id_map.get_by_tmdb_id(db, tmdb_id)

        row = _run(_scenario())
        assert row is not None
        assert row.number == "SSIS-001"
        assert row.provider == "FANZA"
        assert row.cover_url == "https://example.com/a.jpg"

    def test_backfills_missing_cover_url(self, session) -> None:
        tmdb_id = _allocate(session, "SSIS-001")
        _allocate(
            session,
            "SSIS-001",
            provider="FANZA",
            provider_id="ssis00001",
            cover_url="https://example.com/b.jpg",
        )

        async def _scenario():
            async with session() as db:
                return await id_map.get_by_tmdb_id(db, tmdb_id)

        assert _run(_scenario()).cover_url == "https://example.com/b.jpg"

    def test_new_prefix_gets_next_block(self, session) -> None:
        """已有 100~105 时，新前缀拿 106、107…"""
        _seed_blocks(
            session,
            {"SSIS": 100, "ABP": 101, "FFT": 102, "MYWIFE": 103, "START": 104, "AARM": 105},
        )
        assert _allocate(session, "NEWA-001") == 106_000_001
        assert _allocate(session, "NEWB-001") == 107_000_001

    def test_concurrent_new_prefixes_get_distinct_blocks(self, session) -> None:
        _seed_blocks(
            session,
            {"SSIS": 100, "ABP": 101, "FFT": 102, "MYWIFE": 103, "START": 104, "AARM": 105},
        )

        async def _scenario() -> list[int]:
            async def _one(number: str) -> int:
                async with session() as db:
                    return await id_map.allocate(db, number=number)

            return list(await asyncio.gather(_one("RACE-A-001"), _one("RACEB-001")))

        results = _run(_scenario())
        blocks = {result // 1_000_000 for result in results}
        assert blocks == {106, 107}
        assert len(set(results)) == 2
