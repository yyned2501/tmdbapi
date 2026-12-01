"""TMDB API 代理路由层。

将 /3/* 路径的请求转发至 TMDB，并利用本地数据库缓存减少重复调用。
"""
import asyncio
from typing import Any, Dict, Optional

import anyio
import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from api.v1.sync_helper import background_sync
from core.database import get_session, run_with_db_recovery
from core.logger import logger
from core.single_flight import tmdb_single_flight
from core.tmdb_client import tmdb_client
from modules.media.cache_service import NEGATIVE_PLACEHOLDER, cache_service
from modules.scrapers.jav import service as jav_service
from utils.sanitize import sanitize_params, sanitize_repr

router = APIRouter(prefix="/3")


@router.get("/search/movie")
async def search_movie(
    request: Request,
    background_tasks: BackgroundTasks,
    query: str = Query(..., description="搜索关键词"),
    db: AsyncSession = Depends(get_session),
):
    """兼容 TMDB 的电影搜索接口。"""
    return await _proxy_request("search/movie", request, db, background_tasks)


@router.get("/search/tv")
async def search_tv(
    request: Request,
    background_tasks: BackgroundTasks,
    query: str = Query(..., description="搜索关键词"),
    db: AsyncSession = Depends(get_session),
):
    """兼容 TMDB 的剧集搜索接口。"""
    return await _proxy_request("search/tv", request, db, background_tasks)


@router.get("/movie/{movie_id}")
async def get_movie_detail(
    movie_id: str,
    request: Request,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_session),
):
    """兼容 TMDB 的电影详情接口。"""
    return await _proxy_request(f"movie/{movie_id}", request, db, background_tasks)


@router.get("/tv/{tv_id}")
async def get_tv_detail(
    tv_id: str,
    request: Request,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_session),
):
    """兼容 TMDB 的剧集详情接口。"""
    return await _proxy_request(f"tv/{tv_id}", request, db, background_tasks)


@router.get("/tv/{tv_id}/season/{season_number}")
async def get_tv_season_detail(
    tv_id: str,
    season_number: int,
    request: Request,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_session),
):
    """兼容 TMDB 的剧集季度详情接口。"""
    return await _proxy_request(f"tv/{tv_id}/season/{season_number}", request, db, background_tasks)


@router.get("/{path:path}")
async def catch_all_tmdb(
    path: str,
    request: Request,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_session),
):
    """兜底转发所有其他 TMDB 请求。"""
    return await _proxy_request(path, request, db, background_tasks)


async def _load_cache(
    db: AsyncSession,
    endpoint: str,
    params: Dict[str, Any],
) -> tuple[Optional[Dict[str, Any]], bool]:
    """读取缓存，含数据库自愈。"""
    return await run_with_db_recovery(
        lambda: cache_service.get(db, endpoint, params),
        context=f"cache_get:{endpoint}",
    )


async def _save_cache(
    db: AsyncSession,
    endpoint: str,
    params: Dict[str, Any],
    data: Dict[str, Any],
) -> None:
    """写入正缓存，含数据库自愈。"""
    await run_with_db_recovery(
        lambda: cache_service.set(db, endpoint, params, data),
        context=f"cache_set:{endpoint}",
    )


async def _save_negative_cache(
    db: AsyncSession,
    endpoint: str,
    params: Dict[str, Any],
) -> None:
    """写入负缓存，含数据库自愈。"""
    await run_with_db_recovery(
        lambda: cache_service.set_negative(db, endpoint, params),
        context=f"negative_cache_set:{endpoint}",
    )


async def _fetch_tmdb_data(
    endpoint: str,
    params: Dict[str, Any],
    headers: Optional[Dict[str, str]],
    request_query_params: Dict[str, Any],
    auth_header: Optional[str],
) -> Dict[str, Any]:
    """向 TMDB 发起请求，若用户凭据无效则回退到系统默认凭据重试。"""
    try:
        return await tmdb_client.get(endpoint, params=params, headers=headers)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 401 and (auth_header or "api_key" in request_query_params):
            logger.warning(
                f"用户提供的凭据无效，尝试使用系统默认凭据重试: "
                f"endpoint={endpoint} type={type(exc).__name__} detail={sanitize_repr(exc)}"
            )
            retry_query_params = dict(request_query_params)
            retry_query_params.pop("api_key", None)
            full_retry_params = tmdb_client.get_full_params(retry_query_params, endpoint)
            return await tmdb_client.get(endpoint, params=full_retry_params)
        raise


async def _try_jav_result(
    endpoint: str,
    request: Request,
    db: AsyncSession,
) -> Optional[Dict[str, Any]]:
    """番号形态请求分流到本地 metatube；返回 None 表示继续走官方 TMDB。

    只覆盖两类入口（spec §3.0 / §3.4）：
    - `search/movie`、`search/multi`：番号形态的 query
    - `movie/{id}`：映射表整数 id，或番号形态的调试 id
    其余端点一律返回 None，保证 ③ 分支行为与改动前一致。
    """
    if not jav_service.enabled():
        return None

    parts = [part for part in endpoint.split("/") if part]
    try:
        if len(parts) == 2 and parts[0] == "search" and parts[1] in ("movie", "multi"):
            query = request.query_params.get("query")
            if not query:
                return None
            return await jav_service.search(db, query)

        if len(parts) == 2 and parts[0] == "movie":
            return await jav_service.detail(db, parts[1])
    except Exception as exc:
        logger.warning(
            f"JAV 分支异常，回退官方 TMDB: endpoint={endpoint} "
            f"type={type(exc).__name__} detail={sanitize_repr(exc)}"
        )
    return None


async def _proxy_request(
    endpoint: str,
    request: Request,
    db: AsyncSession,
    background_tasks: BackgroundTasks,
):
    """处理 TMDB 代理请求，并对数据库与代理异常做自愈降级。"""
    # JAV 番号前置分流（spec §3.0）：判定为纯本地正则，非番号形态零额外开销；
    # 开关关闭或任何失败都返回 None，请求继续走原有官方 TMDB 链路。
    jav_payload = await _try_jav_result(endpoint, request, db)
    if jav_payload is not None:
        return jav_payload
    auth_header = request.headers.get("Authorization")
    headers = {"Authorization": auth_header} if auth_header else None
    request_query_params = dict(request.query_params)
    params = tmdb_client.get_full_params(request_query_params, endpoint)

    cached_data: Optional[Dict[str, Any]] = None
    is_stale = False

    try:
        cached_data, is_stale = await _load_cache(db, endpoint, params)
    except Exception as exc:
        logger.warning(
            f"读取缓存失败，将降级为直连 TMDB: endpoint={endpoint} "
            f"type={type(exc).__name__} detail={sanitize_repr(exc)}"
        )

    # 负缓存命中：直接返回 404，跳过 TMDB 请求
    if cached_data is NEGATIVE_PLACEHOLDER:
        raise HTTPException(status_code=404, detail="Not Found (negative cache)")

    if cached_data and not is_stale:
        logger.info(f"命中新鲜缓存: endpoint={endpoint}")
        return cached_data

    try:
        if cached_data:
            logger.info(f"缓存已过优先期，尝试请求 TMDB 更新: endpoint={endpoint}")
        else:
            logger.info(f"缓存未命中，请求 TMDB: endpoint={endpoint}")

        # 同一 key 的并发请求合并为一次 TMDB 调用（防止缓存击穿）
        sf_key = cache_service._generate_key(endpoint, params)

        async def _fetch_and_cache() -> Dict[str, Any]:
            data = await _fetch_tmdb_data(
                endpoint,
                params,
                headers,
                request_query_params,
                auth_header,
            )
            try:
                await _save_cache(db, endpoint, params, data)
            except Exception as exc:
                logger.warning(
                    f"写入缓存失败，本次请求继续返回 TMDB 数据: endpoint={endpoint} "
                    f"type={type(exc).__name__} detail={sanitize_repr(exc)}"
                )
            background_tasks.add_task(background_sync, data, endpoint)
            return data

        data = await tmdb_single_flight.execute(sf_key, _fetch_and_cache)
        return data

    except Exception as exc:
        if cached_data:
            logger.warning(
                f"请求 TMDB 失败，回退到过期缓存: endpoint={endpoint} "
                f"type={type(exc).__name__} detail={sanitize_repr(exc)}"
            )
            return cached_data

        if isinstance(exc, httpx.HTTPStatusError):
            status_code = exc.response.status_code
            log_func = logger.warning if status_code == 404 or status_code >= 500 else logger.error
            log_func(
                f"TMDB API 请求失败: endpoint={endpoint} status_code={status_code} "
                f"type={type(exc).__name__} detail={sanitize_repr(exc)}"
            )

            # 404 写负缓存，避免后续重复请求
            if status_code == 404:
                try:
                    await _save_negative_cache(db, endpoint, params)
                except Exception as neg_exc:
                    logger.warning(
                        f"写入负缓存失败: endpoint={endpoint} "
                        f"type={type(neg_exc).__name__} detail={sanitize_repr(neg_exc)}"
                    )

            raise HTTPException(
                status_code=status_code,
                detail=f"TMDB API error: {exc.response.text}",
            )

        is_network_err = isinstance(exc, (httpx.RequestError, anyio.ClosedResourceError)) or type(exc).__name__ == "ClosedResourceError"
        if is_network_err:
            logger.warning(
                f"代理请求发生网络/代理超时错误: endpoint={endpoint} type={type(exc).__name__} detail={sanitize_repr(exc)}"
            )
            raise HTTPException(status_code=502, detail="Bad Gateway")

        logger.error(
            f"代理请求发生意外错误: endpoint={endpoint} type={type(exc).__name__} detail={sanitize_repr(exc)}"
        )
        raise HTTPException(status_code=500, detail="Internal Server Error")