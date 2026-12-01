"""TMDB 官方图片兜底代理客户端（全项目唯一入口：image.tmdb.org 只在这里请求）。

为什么需要这一层：
- SA（Symedia）的 `tmdb_image_domain` 指向本服务后，`/t/p/{size}/{file_path}` 里既有
  自建 JAV 海报（`jav/...`，走 metatube），也有普通 TMDB 海报
  （`yTapYDvTQgxKUdilCYXRrGfpofj.jpg`）。前者由 `api/v1/jav_proxy.py` 处理，
  后者必须在这里转发，否则切域名后所有正常海报 404。
- 安全：只允许「白名单尺寸 + 严格文件路径 + 固定 host」拼接，**任何用户输入都不得
  成为完整 URL 或 host**，防止本服务被当成开放代理/通用下载器。
"""

from __future__ import annotations

import re
from contextlib import asynccontextmanager
from typing import AsyncIterator, Optional

import httpx

from core.config import config

# 上游固定主机：唯一允许的出口
_IMAGE_HOST = "image.tmdb.org"
_IMAGE_BASE_URL = f"https://{_IMAGE_HOST}/t/p"

# TMDB 官方 /t/p 支持的尺寸白名单，其余一律拒绝
ALLOWED_SIZES = frozenset(
    {
        "w45",
        "w92",
        "w154",
        "w185",
        "w300",
        "w342",
        "w500",
        "w780",
        "w1280",
        "h632",
        "original",
    }
)

# 文件路径：字母数字/下划线/连字符/斜杠 + 单个扩展名；不允许协议、userinfo、编码逃避
_FILE_PATH_RE = re.compile(r"^[A-Za-z0-9_\-/]+\.[A-Za-z]{2,5}$")
_FORBIDDEN_TOKENS = ("..", "//", "\\", ":", "@", "?", "#", "%", "\x00")
_MAX_PATH_LENGTH = 256

# 连接 10s、读取 30s（任务硬要求）
_TIMEOUT = httpx.Timeout(30.0, connect=10.0)


def build_image_url(size: str, file_path: str) -> Optional[str]:
    """把用户输入拼成固定的 image.tmdb.org 地址；非法输入返回 None（调用方回 404）。

    >>> build_image_url("w500", "yTapYDvTQgxKUdilCYXRrGfpofj.jpg")
    'https://image.tmdb.org/t/p/w500/yTapYDvTQgxKUdilCYXRrGfpofj.jpg'
    >>> build_image_url("w999", "abc.jpg") is None
    True
    """
    if size not in ALLOWED_SIZES:
        return None

    path = file_path or ""
    if not path or len(path) > _MAX_PATH_LENGTH:
        return None
    # 绝对路径注入 / 协议注入一律拒绝（前面不允许出现 / 或 http）
    if path[0] in "/\\" or path.lower().startswith("http"):
        return None
    # `..`、`//`、`%2e%2e`、`user@host`、反斜杠、查询串等一律拒绝
    if any(token in path for token in _FORBIDDEN_TOKENS):
        return None
    if _FILE_PATH_RE.fullmatch(path) is None:
        return None

    return f"{_IMAGE_BASE_URL}/{size}/{path}"


def _resolve_proxy_url() -> Optional[str]:
    """出口代理：与 TMDB API 请求同源（`config.toml` 的 `[proxy]`）。"""
    proxy_cfg = getattr(config, "proxy", None)
    if proxy_cfg is None or not bool(getattr(proxy_cfg, "enabled", False)):
        return None
    return getattr(proxy_cfg, "https", None) or getattr(proxy_cfg, "http", None)


class TmdbImageClient:
    """image.tmdb.org 的流式客户端（复用连接池，不整块读内存）。

    本客户端只请求公网 image.tmdb.org；内网 metatube 图片由
    `modules.scrapers.jav.metatube_client` 负责，两者互不共用客户端，因此内网请求
    不会被这里的外网代理配置带偏。
    """

    def __init__(self) -> None:
        self._client: Optional[httpx.AsyncClient] = None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                proxy=_resolve_proxy_url(),
                timeout=_TIMEOUT,
                limits=httpx.Limits(max_connections=50, max_keepalive_connections=10),
                follow_redirects=False,
            )
        return self._client

    async def close(self) -> None:
        """关闭底层连接池（应用关闭时调用）。"""
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    @asynccontextmanager
    async def stream(self, url: str) -> AsyncIterator[httpx.Response]:
        """以流式方式打开上游响应；调用方负责在上下文内消费。"""
        host = httpx.URL(url).host
        if host != _IMAGE_HOST:
            raise ValueError(f"非法的 TMDB 图片地址 host: {host}")

        client = await self._get_client()
        # 不发任何客户端 header：Authorization / Cookie 一律不透传给 image.tmdb.org
        async with client.stream("GET", url, timeout=_TIMEOUT) as response:
            yield response


tmdb_image_client = TmdbImageClient()

__all__ = ["ALLOWED_SIZES", "TmdbImageClient", "build_image_url", "tmdb_image_client"]
