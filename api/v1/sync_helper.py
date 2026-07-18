"""后台同步模块：将 TMDB 代理请求返回的数据异步同步到本地媒体库。"""
import asyncio
from typing import Any, Dict, Optional

from core.database import async_session_factory, run_with_db_recovery
from core.logger import logger
from modules.media.service import media_service
from modules.scrapers.base import ScraperMediaResult
from utils.sanitize import sanitize_repr

# 限制后台同步任务的并发数，防止内存泄漏和数据库压力
sync_semaphore = asyncio.Semaphore(5)


async def background_sync(data: Dict[str, Any], endpoint: str):
    """后台同步 TMDB 数据到本地媒体库。"""
    async with sync_semaphore:
        try:
            results_to_sync = []

            if "results" in data and isinstance(data["results"], list):
                for item in data["results"]:
                    res = _map_to_scraper_result(item)
                    if res:
                        results_to_sync.append(res)
            elif "id" in data:
                res = _map_to_scraper_result(data)
                if res:
                    results_to_sync.append(res)

            if not results_to_sync:
                return

            async def _sync_operation() -> None:
                async with async_session_factory() as session:
                    await media_service.sync_results(session, results_to_sync)

            await run_with_db_recovery(
                _sync_operation,
                context=f"background_sync:{endpoint}",
            )
            logger.info(f"后台同步完成: endpoint={endpoint} synced_count={len(results_to_sync)}")
        except Exception as exc:
            logger.warning(
                f"后台同步失败，已跳过本次同步: endpoint={endpoint} "
                f"type={type(exc).__name__} detail={sanitize_repr(exc)}"
            )


def _map_to_scraper_result(item: Dict[str, Any]) -> Optional[ScraperMediaResult]:
    """将 TMDB 原始数据映射为内部通用的 ScraperMediaResult。"""
    try:
        if "id" not in item:
            return None

        return ScraperMediaResult(
            title=item.get("title") or item.get("name") or "Unknown",
            original_title=item.get("original_title") or item.get("original_name"),
            overview=item.get("overview"),
            release_date=item.get("release_date") or item.get("first_air_date"),
            poster_path=item.get("poster_path"),
            backdrop_path=item.get("backdrop_path"),
            adult=item.get("adult", False),
            source="tmdb",
            source_id=str(item.get("id")),
            raw_data=item,
        )
    except Exception as exc:
        logger.warning(
            f"映射 TMDB 数据失败，已跳过该条记录: type={type(exc).__name__} detail={repr(exc)}"
        )
        return None