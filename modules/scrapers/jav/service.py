"""JAV 接入编排层：缓存、单飞、番号降级查询与官方 TMDB 回退。

决策顺序（spec §3.0）：
① 番号形态判定（纯本地）→ 非番号直接返回 None（调用方走 ③ 官方 TMDB）
② 番号 → metatube；命中返回 JAV 结果，未命中/超时返回 None（调用方回退 ③）
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from core.logger import logger
from core.single_flight import tmdb_single_flight
from modules.media.cache_service import NEGATIVE_PLACEHOLDER, cache_service
from modules.scrapers.jav import id_map, payload
from modules.scrapers.jav import number as number_mod
from modules.scrapers.jav import settings as jav_settings_mod
from modules.scrapers.jav.metatube_client import MetaTubeError, metatube_client
from utils.sanitize import sanitize_repr

SEARCH_ENDPOINT = "jav:search"
MOVIE_ENDPOINT = "jav:movie"
NEGATIVE_ENDPOINT = "jav:neg"


def enabled() -> bool:
    """`[jav] enabled` 开关；关闭时整条 JAV 分支不执行。"""
    return bool(jav_settings_mod.jav_settings().enabled)


async def _cache_read(
    db: Any, endpoint: str, params: Dict[str, Any]
) -> Tuple[Any, bool]:
    """读 JAV 缓存；数据库异常时退化为未命中。"""
    try:
        return await cache_service.get(db, endpoint, params)
    except Exception as exc:
        logger.warning(
            f"读取 JAV 缓存失败，按未命中处理: endpoint={endpoint} "
            f"type={type(exc).__name__} detail={sanitize_repr(exc)}"
        )
        return None, False


async def _cache_write(db: Any, endpoint: str, params: Dict[str, Any], data: Dict[str, Any]) -> None:
    """写 JAV 正缓存；失败不影响本次返回。"""
    try:
        await cache_service.set(db, endpoint, params, data)
    except Exception as exc:
        logger.warning(
            f"写入 JAV 缓存失败: endpoint={endpoint} "
            f"type={type(exc).__name__} detail={sanitize_repr(exc)}"
        )


async def _cache_write_negative(db: Any, number: str) -> None:
    """写 JAV 负缓存，避免误判影视每次都要等 25s。"""
    try:
        await cache_service.set_negative(db, NEGATIVE_ENDPOINT, {"number": number})
    except Exception as exc:
        logger.warning(
            f"写入 JAV 负缓存失败: number={number} "
            f"type={type(exc).__name__} detail={sanitize_repr(exc)}"
        )


async def _cache_delete_negative(db: Any, numbers: List[str]) -> None:
    """命中后清掉对应负缓存（含另一种写法），让「先失败后成功」能自动恢复。"""
    for number in number_mod.negative_key_forms(numbers):
        try:
            await cache_service.delete(db, NEGATIVE_ENDPOINT, {"number": number})
        except Exception as exc:
            logger.warning(
                f"清除 JAV 负缓存失败: number={number} "
                f"type={type(exc).__name__} detail={sanitize_repr(exc)}"
            )


async def _search_upstream(
    db: Any, candidates: List[number_mod.NumberCandidate]
) -> Optional[Dict[str, Any]]:
    """按候选顺序查 metatube，命中后分配 id 并缓存。"""
    numbers = [candidate.number for candidate in candidates]
    matched: Optional[Dict[str, Any]] = None
    got_response = False

    for candidate in candidates:
        try:
            items = await metatube_client.search(candidate.query)
        except MetaTubeError as exc:
            logger.warning(
                f"metatube 搜索失败，尝试下一个候选: query={candidate.query} "
                f"type={type(exc).__name__} detail={sanitize_repr(exc)}"
            )
            continue
        got_response = True
        if not items:
            continue
        matched = number_mod.match_item(items, numbers)
        if matched is not None:
            break

    if matched is None:
        # 只有 metatube 真的回了「查不到」才写负缓存，网络故障不能污染 1 小时
        if got_response:
            await _cache_write_negative(db, numbers[0])
        return None

    canonical = number_mod.normalize(str(matched.get("number") or numbers[0]))
    # 命中即自愈：请求写法与 provider 写法的 jav:neg 都要删掉，否则 TTL 内仍被挡回官方 TMDB
    await _cache_delete_negative(db, [*numbers, canonical])
    provider_id = matched.get("id")
    tmdb_id = await id_map.allocate(
        db,
        number=canonical,
        provider=matched.get("provider"),
        provider_id=str(provider_id) if provider_id is not None else None,
        cover_url=matched.get("cover_url"),
    )
    result = payload.build_search_result(tmdb_id, canonical, matched)
    body = payload.build_search_payload([result])
    await _cache_write(db, SEARCH_ENDPOINT, {"query": numbers[0]}, body)
    return body


async def search(db: Any, raw_query: str) -> Optional[Dict[str, Any]]:
    """搜索入口：非番号形态或未命中返回 None（由调用方回退官方 TMDB）。"""
    if not enabled():
        return None
    candidates = number_mod.candidate_numbers(raw_query)
    if not candidates:
        return None

    cache_number = candidates[0].number
    negative, _ = await _cache_read(db, NEGATIVE_ENDPOINT, {"number": cache_number})
    if negative is NEGATIVE_PLACEHOLDER:
        logger.info(f"命中 JAV 负缓存，回退官方 TMDB: number={cache_number}")
        return None

    cached, is_stale = await _cache_read(db, SEARCH_ENDPOINT, {"query": cache_number})
    if cached is NEGATIVE_PLACEHOLDER:
        return None
    cached_body = cached if isinstance(cached, dict) else None
    if cached_body is not None and not is_stale:
        logger.info(f"命中 JAV 搜索缓存: number={cache_number}")
        return cached_body

    try:
        fresh = await tmdb_single_flight.execute(
            f"jav:search:{cache_number}",
            lambda: _search_upstream(db, candidates),
        )
    except Exception as exc:
        logger.warning(
            f"JAV 搜索失败，回退官方 TMDB: number={cache_number} "
            f"type={type(exc).__name__} detail={sanitize_repr(exc)}"
        )
        return cached_body

    return fresh or cached_body


async def _fetch_detail(db: Any, tmdb_id: int, row: Any) -> Optional[Dict[str, Any]]:
    """从 metatube 取详情并映射为 TMDB 电影对象。"""
    if not row.provider or not row.provider_id:
        logger.warning(f"JAV 映射缺少 provider 信息，跳过详情: number={row.number}")
        return None
    item = await metatube_client.get_movie(row.provider, row.provider_id)
    if not item:
        return None
    body = payload.build_movie_detail(tmdb_id, row.number, item)
    await _cache_write(db, MOVIE_ENDPOINT, {"id": tmdb_id}, body)
    return body


async def _detail_by_id(db: Any, tmdb_id: int) -> Optional[Dict[str, Any]]:
    """按映射表的整数 id 取详情。"""
    row = await id_map.get_by_tmdb_id(db, tmdb_id)
    if row is None:
        return None

    cached, is_stale = await _cache_read(db, MOVIE_ENDPOINT, {"id": tmdb_id})
    cached_body = cached if isinstance(cached, dict) else None
    if cached_body is not None and not is_stale:
        logger.info(f"命中 JAV 详情缓存: tmdb_id={tmdb_id}")
        return cached_body

    try:
        fresh = await tmdb_single_flight.execute(
            f"jav:movie:{tmdb_id}",
            lambda: _fetch_detail(db, tmdb_id, row),
        )
    except Exception as exc:
        logger.warning(
            f"JAV 详情失败，尝试使用旧缓存: tmdb_id={tmdb_id} "
            f"type={type(exc).__name__} detail={sanitize_repr(exc)}"
        )
        return cached_body

    return fresh or cached_body


async def _detail_by_number(db: Any, candidates: List[number_mod.NumberCandidate]) -> Optional[Dict[str, Any]]:
    """非数字 id 的调试入口：先查映射，查不到就走一次搜索。"""
    row = None
    for candidate in candidates:
        row = await id_map.get_by_number(db, candidate.number)
        if row is not None:
            break

    if row is None:
        body = await search(db, candidates[0].query)
        results = (body or {}).get("results") or []
        if not results:
            return None
        row = await id_map.get_by_tmdb_id(db, int(results[0]["id"]))
        if row is None:
            return None

    return await _detail_by_id(db, int(row.tmdb_id))


async def detail(db: Any, token: str) -> Optional[Dict[str, Any]]:
    """`/3/movie/{id}` 入口：数字 id 查映射表，非数字按番号解析。"""
    if not enabled():
        return None
    token = (token or "").strip()
    if not token:
        return None

    if token.isdigit():
        tmdb_id = int(token)
        # TMDB 现役 id 都远小于号段起点，直接跳过 DB 查询
        if tmdb_id < id_map.segment_start():
            return None
        return await _detail_by_id(db, tmdb_id)

    candidates = number_mod.candidate_numbers(token)
    if not candidates:
        return None
    return await _detail_by_number(db, candidates)


__all__ = ["detail", "enabled", "search"]
