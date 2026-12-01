"""JAV 番号 ↔ 整数 tmdb_id 的映射模型。

SA 的 `moviecache`/`tvcache` 是单列主键（rowid 别名），只收整数，
因此番号不能直接当 id，必须由本表分配整数（spec §3.2）。
"""
from __future__ import annotations

from sqlalchemy import BigInteger, Column, DateTime, Index, Integer, String, Text, func

from core.database import Base


class JavPrefix(Base):
    """前缀块号：每个番号前缀独占一个 3 位块号（`100` 起自增）。"""

    __tablename__ = "jav_prefix"

    prefix = Column(String(32), primary_key=True)
    # spec §3.2 v5：块号是 id 的高 3 位，必须显式可读（`SSIS=100`、`ABP=101`…）
    block = Column(Integer, nullable=False, unique=True)
    # 历史列：号段起点 = block * 1e6，保留兼容
    base = Column(BigInteger, nullable=False, unique=True)
    # 历史列：v5 起 id 不再自增，next_seq 不参与分配
    next_seq = Column(Integer, nullable=False, default=1, server_default="1")
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    def __repr__(self) -> str:
        return f"<JavPrefix(prefix='{self.prefix}', block={self.block}, base={self.base})>"


class JavNumber(Base):
    """归一化番号 → 分配给 SA 的整数 id。"""

    __tablename__ = "jav_number"
    # 同一 id 可能对应多种写法（`ABP-447` / `ABP-0447`），故 tmdb_id 只建普通索引
    __table_args__ = (Index("idx_jav_number_tmdb_id", "tmdb_id", unique=False),)

    number = Column(String(64), primary_key=True)
    tmdb_id = Column(BigInteger, nullable=False)
    provider = Column(String(64))
    provider_id = Column(String(128))
    # spec §3.5 要求「查 jav_number 得 provider/provider_id/cover_url」，故持久化封面地址
    cover_url = Column(Text)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    def __repr__(self) -> str:
        return f"<JavNumber(number='{self.number}', tmdb_id={self.tmdb_id})>"


__all__ = ["JavNumber", "JavPrefix"]
