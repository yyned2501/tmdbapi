"""MetaTube Server 客户端（全项目唯一入口：所有 metatube 调用必须经过本模块）。

外部事实（实测，spec §1）：
- 搜索 `GET /v1/movies/search?q=<番号>` → `{"data": [...], "error": null}`
- 详情 `GET /v1/movies/{provider}/{id}` → `{"data": {...}, "error": null}`
- 图片必须带 `?url=<cover_url>`，否则可能 404：
  `/v1/images/primary/{provider}/{id}?url=...`（竖版海报）
  `/v1/images/thumb/{provider}/{id}?url=...`（横版，可当 backdrop）
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict, List, Optional
from urllib.parse import quote

import httpx

from core.logger import logger
from modules.scrapers.jav import settings as jav_settings_mod

# 图片类型 → metatube 端点段
_IMAGE_KIND = {"poster": "primary", "backdrop": "thumb"}


class MetaTubeError(RuntimeError):
    """MetaTube 调用失败（网络/超时/非法响应）。"""


class MetaTubeClient:
    """MetaTube Server 的异步客户端，复用连接池。"""

    def __init__(self) -> None:
        self._client: Optional[httpx.AsyncClient] = None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                limits=httpx.Limits(max_connections=50, max_keepalive_connections=10),
            )
        return self._client

    async def close(self) -> None:
        """关闭底层连接池。"""
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    async def _get_json(
        self,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        timeout: float,
    ) -> Any:
        settings = jav_settings_mod.jav_settings()
        url = f"{settings.metatube_base}{path}"
        try:
            client = await self._get_client()
            response = await client.get(url, params=params, timeout=timeout)
        except httpx.HTTPError as exc:
            raise MetaTubeError(
                f"metatube 请求失败: path={path} type={type(exc).__name__}"
            ) from exc

        try:
            payload = response.json()
        except ValueError as exc:
            raise MetaTubeError(f"metatube 响应非 JSON: path={path}") from exc

        if response.status_code >= 500:
            raise MetaTubeError(f"metatube 服务端错误: path={path} status={response.status_code}")

        if isinstance(payload, dict) and payload.get("error"):
            return None
        return payload.get("data") if isinstance(payload, dict) else None

    async def search(self, query: str) -> List[Dict[str, Any]]:
        """按关键词搜索，返回结果列表（未命中返回空列表）。"""
        settings = jav_settings_mod.jav_settings()
        data = await self._get_json(
            "/v1/movies/search",
            params={"q": query},
            timeout=settings.search_timeout_seconds,
        )
        if not data:
            return []
        if not isinstance(data, list):
            raise MetaTubeError(f"metatube 搜索结果结构非法: type={type(data).__name__}")
        logger.info(f"metatube 搜索完成: query={query} hits={len(data)}")
        return data

    async def get_movie(self, provider: str, provider_id: str) -> Optional[Dict[str, Any]]:
        """按 provider + provider_id 取详情。"""
        settings = jav_settings_mod.jav_settings()
        path = f"/v1/movies/{quote(str(provider), safe='')}/{quote(str(provider_id), safe='')}"
        data = await self._get_json(path, timeout=settings.detail_timeout_seconds)
        if not isinstance(data, dict):
            return None
        return data

    def image_url(self, kind: str, provider: str, provider_id: str, cover_url: str) -> str:
        """拼 metatube 图片地址（必须带 `?url=`，实测裸请求可能 404）。"""
        segment = _IMAGE_KIND.get(kind, "primary")
        settings = jav_settings_mod.jav_settings()
        return (
            f"{settings.metatube_base}/v1/images/{segment}/"
            f"{quote(str(provider), safe='')}/{quote(str(provider_id), safe='')}"
            f"?url={quote(str(cover_url), safe='')}"
        )

    @asynccontextmanager
    async def stream_image(
        self, kind: str, provider: str, provider_id: str, cover_url: str
    ) -> AsyncIterator[httpx.Response]:
        """以流式方式打开图片响应，调用方负责在上下文内消费。"""
        settings = jav_settings_mod.jav_settings()
        url = self.image_url(kind, provider, provider_id, cover_url)
        client = await self._get_client()
        async with client.stream("GET", url, timeout=settings.image_timeout_seconds) as response:
            yield response


metatube_client = MetaTubeClient()

__all__ = ["MetaTubeClient", "MetaTubeError", "metatube_client"]
