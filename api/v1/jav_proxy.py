"""JAV 图片路由：把 `/t/p/{size}/jav/{tmdb_id}/poster.jpg|backdrop.jpg`
流式转发到本地 metatube-server（spec §3.5）。

要点：
- metatube 图片必须带 `?url=<cover_url>`，由 `metatube_client.image_url` 负责拼接
- **不做 302 重定向**（SA 下载器是否跟随未验证），一律流式代理
- 只认 `/jav/` 命名空间，其他路径直接 404，不转发 TMDB
"""
from __future__ import annotations

import re
from typing import Any, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from api.v1.image_proxy import serve_tmdb_image
from core.database import get_session, run_with_db_recovery
from core.logger import logger
from modules.scrapers.jav import id_map
from modules.scrapers.jav import settings as jav_settings_mod
from modules.scrapers.jav.metatube_client import metatube_client
from utils.sanitize import sanitize_repr

router = APIRouter()

_IMAGE_PATH_RE = re.compile(r"^jav/(?P<tmdb_id>\d{1,18})/(?P<kind>poster|backdrop)\.jpg$")

__all__ = ["router"]


def _parse_image_path(path: str) -> Optional[Tuple[int, str]]:
    """解析 `jav/{tmdb_id}/{kind}.jpg`，非法路径返回 None。"""
    match = _IMAGE_PATH_RE.match((path or "").strip("/"))
    if match is None:
        return None
    return int(match.group("tmdb_id")), match.group("kind")


@router.api_route("/t/p/{size}/{path:path}", methods=["GET", "HEAD"])
async def serve_jav_image(
    size: str,
    path: str,
    request: Request,
    db: AsyncSession = Depends(get_session),
) -> Any:
    """按整数 id 反查映射并用流式响应转发 metatube 图片。"""
    # 非 `jav/` 命名空间 → 普通 TMDB 图片兜底转发（SA 切 image_domain 后正常海报靠它）
    if not (path or "").strip("/").startswith("jav/"):
        return await serve_tmdb_image(size, path, request)

    if not jav_settings_mod.jav_settings().enabled:
        raise HTTPException(status_code=404)

    target = _parse_image_path(path)
    if target is None:
        raise HTTPException(status_code=404)
    tmdb_id, kind = target

    try:
        row = await run_with_db_recovery(
            lambda: id_map.get_by_tmdb_id(db, tmdb_id),
            context=f"jav_image:{tmdb_id}",
        )
    except Exception as exc:
        logger.warning(
            f"JAV 图片查询映射失败: tmdb_id={tmdb_id} "
            f"type={type(exc).__name__} detail={sanitize_repr(exc)}"
        )
        raise HTTPException(status_code=404)

    if row is None or not row.provider or not row.provider_id or not row.cover_url:
        raise HTTPException(status_code=404)

    stream_ctx = metatube_client.stream_image(kind, row.provider, row.provider_id, row.cover_url)
    try:
        upstream = await stream_ctx.__aenter__()
    except Exception as exc:
        logger.warning(
            f"JAV 图片上游不可达: tmdb_id={tmdb_id} kind={kind} "
            f"type={type(exc).__name__} detail={sanitize_repr(exc)}"
        )
        raise HTTPException(status_code=404)

    if upstream.status_code != 200:
        await stream_ctx.__aexit__(None, None, None)
        logger.info(f"JAV 图片上游返回非 200: tmdb_id={tmdb_id} status={upstream.status_code}")
        raise HTTPException(status_code=404)

    media_type = upstream.headers.get("content-type") or "image/jpeg"
    headers = {"Cache-Control": "public, max-age=604800"}

    # HEAD 只需响应头，避免下载整张图
    if request.method == "HEAD":
        length = upstream.headers.get("content-length")
        if length:
            headers["Content-Length"] = length
        await stream_ctx.__aexit__(None, None, None)
        return Response(status_code=200, headers=headers, media_type=media_type)

    async def _body():
        try:
            async for chunk in upstream.aiter_bytes():
                yield chunk
        finally:
            await stream_ctx.__aexit__(None, None, None)

    return StreamingResponse(_body(), media_type=media_type, headers=headers)
