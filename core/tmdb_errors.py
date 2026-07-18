"""TMDB 网络错误分类。"""

import anyio
import httpx

RECOVERABLE_REQUEST_ERRORS = (
    httpx.RequestError,
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.ReadError,
    httpx.ReadTimeout,
    httpx.WriteError,
    httpx.WriteTimeout,
    httpx.CloseError,
    httpx.PoolTimeout,
    httpx.RemoteProtocolError,
    httpx.ProxyError,
    anyio.ClosedResourceError,
)

_RECOVERABLE_ERROR_KEYWORDS = (
    "connection refused",
    "connection reset",
    "connection aborted",
    "connection closed",
    "broken pipe",
    "proxy",
    "closedresourceerror",
)


def should_recreate_client(exc: Exception) -> bool:
    """判断异常是否需要重建共享 HTTP 客户端。"""
    if isinstance(exc, RECOVERABLE_REQUEST_ERRORS):
        return True
    if type(exc).__name__ == "ClosedResourceError":
        return True
    detail = repr(exc).lower()
    return any(keyword in detail for keyword in _RECOVERABLE_ERROR_KEYWORDS)
