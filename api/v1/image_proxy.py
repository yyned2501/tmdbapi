"""TMDB 官方图片转发：`GET|HEAD /t/p/{size}/{file_path}`。

背景：SA 把 `tmdb_image_domain` 指向本服务后，普通电影/剧集海报（如
`/t/p/w500/yTapYDvTQgxKUdilCYXRrGfpofj.jpg`）也落到这条路由上，必须流式转发到
`https://image.tmdb.org/t/p/{size}/{file_path}`，否则全部 404。

安全约束（见 `core/tmdb_image_client.build_image_url`）：
- size 白名单、file_path 严格正则、host 写死，用户输入不得成为 URL/host
- 只接受 `image/*` 上游响应，防止被当通用下载器
- 不透传客户端 header（尤其 Authorization）到 image.tmdb.org
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response, StreamingResponse

from core.logger import logger
from core.tmdb_image_client import build_image_url, tmdb_image_client
from utils.sanitize import sanitize_repr

router = APIRouter()

__all__ = ["router", "serve_tmdb_image"]

_CACHE_HEADERS = {"Cache-Control": "public, max-age=604800"}


@router.api_route("/t/p/{size}/{file_path:path}", methods=["GET", "HEAD"])
async def serve_tmdb_image(size: str, file_path: str, request: Request) -> Any:
    """校验后流式转发 TMDB 官方图片；非法路径/上游 404 → 404，网络故障 → 502。"""
    # SA 拼 URL 时把 TMDB 自带的 `/` 前导符与 `/t/p/{size}/` 叠加成 `//`，
    # 这里去掉首尾斜杠后再交给 build_image_url；安全护栏（禁 `..`/`//`/协议注入）保持不变。
    file_path = (file_path or "").strip("/")
    url = build_image_url(size, file_path)
    if url is None:
        logger.warning(f"拒绝非法 TMDB 图片路径: size={size} path={file_path}")
        raise HTTPException(status_code=404)

    stream_ctx = tmdb_image_client.stream(url)
    try:
        upstream = await stream_ctx.__aenter__()
    except Exception as exc:
        logger.warning(
            f"TMDB 图片上游不可达: size={size} path={file_path} "
            f"type={type(exc).__name__} detail={sanitize_repr(exc)}"
        )
        raise HTTPException(status_code=502)

    status_code = upstream.status_code
    content_type = (
        (upstream.headers.get("content-type") or "").split(";")[0].strip().lower()
    )
    content_length = upstream.headers.get("content-length")

    # 只放行 200 + image/* 的上游响应；其余在关闭上游后立即拒绝
    if status_code != 200 or not content_type.startswith("image/"):
        await stream_ctx.__aexit__(None, None, None)
        if status_code == 404:
            logger.info(f"TMDB 图片不存在: size={size} path={file_path}")
            raise HTTPException(status_code=404)
        if status_code == 200:
            logger.warning(
                f"TMDB 图片上游返回非图片类型，已拒绝: size={size} path={file_path} "
                f"content_type={content_type or 'none'}"
            )
            raise HTTPException(status_code=404)
        logger.warning(
            f"TMDB 图片上游异常状态: size={size} path={file_path} status={status_code}"
        )
        raise HTTPException(status_code=502)

    headers = dict(_CACHE_HEADERS)
    if content_length:
        headers["Content-Length"] = content_length

    # HEAD 只需响应头，避免下载整张图
    if request.method == "HEAD":
        await stream_ctx.__aexit__(None, None, None)
        return Response(status_code=200, headers=headers, media_type=content_type)

    async def _body():
        try:
            async for chunk in upstream.aiter_bytes():
                yield chunk
        finally:
            await stream_ctx.__aexit__(None, None, None)

    return StreamingResponse(_body(), media_type=content_type, headers=headers)
