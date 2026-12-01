"""JAV 前缀分块映射表测试（真实 PostgreSQL 临时 schema）。

数据库不可达时自动跳过；表建在 `jav_test_<pid>` schema 内并在结束时删除，
不触碰线上 `jav_number` / `jav_prefix` 数据。
"""
from __future__ import annotations

import asyncio
import os
from typing import Any, Callable, Coroutine

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from core.config import config
from core.database import Base
from modules.jav.models import JavNumber, JavPrefix
from modules.scrapers.jav import id_map

SCHEMA = f"jav_test_{os.getpid()}"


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


class TestPrefixOf:
    """前缀提取（纯函数）。"""

    @pytest.mark.parametrize(
        ("number", "expected"),
        [
            ("SSIS-001", "SSIS"),
            ("259LUXU-1872", "259LUXU"),
            ("10MUSUME-032026-01", "10MUSUME"),
            ("FC2-4802496", "FC2"),
            ("ssis-001", "SSIS"),
        ],
    )
    def test_prefix(self, number: str, expected: str) -> None:
        assert id_map.prefix_of(number) == expected


class TestAllocation:
    """号段分配与反查。"""

    def test_allocate_is_idempotent(self, session) -> None:
        first = _allocate(session, "SSIS-001", provider="FANZA", provider_id="ssis00001")
        second = _allocate(session, "SSIS-001", provider="FANZA", provider_id="ssis00001")
        assert first == second

    def test_id_isolated_from_tmdb_range(self, session) -> None:
        tmdb_id = _allocate(session, "SSIS-001")
        assert tmdb_id >= 100_000_000
        assert len(str(tmdb_id)) == 9

    def test_same_prefix_increments(self, session) -> None:
        first = _allocate(session, "SSIS-001")
        second = _allocate(session, "SSIS-002")
        assert second == first + 1

    def test_different_prefix_gets_new_block(self, session) -> None:
        ssis = _allocate(session, "SSIS-001")
        abp = _allocate(session, "ABP-477")
        assert ssis == 100_000_001
        assert abp == 101_000_001
        assert ssis != abp

    def test_reverse_lookup(self, session) -> None:
        tmdb_id = _allocate(
            session, "SSIS-001", provider="FANZA", provider_id="ssis00001",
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

    def test_existing_number_does_not_consume_seq(self, session) -> None:
        _allocate(session, "SSIS-001")
        _allocate(session, "SSIS-001")
        second = _allocate(session, "SSIS-002")
        assert second == 100_000_002

    def test_backfills_missing_cover_url(self, session) -> None:
        tmdb_id = _allocate(session, "SSIS-001")
        _allocate(
            session, "SSIS-001", provider="FANZA", provider_id="ssis00001",
            cover_url="https://example.com/b.jpg",
        )

        async def _scenario():
            async with session() as db:
                return await id_map.get_by_tmdb_id(db, tmdb_id)

        row = _run(_scenario())
        assert row.cover_url == "https://example.com/b.jpg"

    def test_segment_full_extends_block(self, session, monkeypatch) -> None:
        monkeypatch.setattr(id_map, "segment_size", lambda: 2)
        first = _allocate(session, "SSIS-001")
        second = _allocate(session, "SSIS-002")
        third = _allocate(session, "SSIS-003")

        assert first == 100_000_001
        assert second == 100_000_002
        # 块 base=100000000 的 2 个槽位用满后，从下一块 base=100000002 续号
        assert third == 100_000_003
        assert len({first, second, third}) == 3

    def test_concurrent_allocate_same_number(self, session) -> None:
        async def _scenario() -> list[int]:
            async def _one() -> int:
                async with session() as db:
                    return await id_map.allocate(db, number="SSIS-001")

            return await asyncio.gather(_one(), _one())

        results = _run(_scenario())
        assert results[0] == results[1]

        async def _count() -> int:
            async with session() as db:
                rows = (await db.execute(text("SELECT count(*) FROM jav_number"))).scalar()
                return int(rows)

        assert _run(_count()) == 1

    def test_unknown_prefix_still_allocates(self, session) -> None:
        """异形番号（无连字符分段）也应落段内。"""
        tmdb_id = _allocate(session, "10MUSUME-032026-01")
        assert tmdb_id == 100_000_001
