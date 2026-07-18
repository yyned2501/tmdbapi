"""单飞（Single-Flight）：同一 key 的并发请求合并为一次上游调用。

用于防止缓存击穿：当多个并发请求同时命中同一个冷缓存 key 时，
只让第一个请求实际访问 TMDB，其余等待第一个的结果直接复用。
"""
import asyncio
from typing import Any, Callable, Coroutine


class SingleFlight:
    """同一 key 的并发请求合并器。"""

    def __init__(self):
        self._in_flight: dict[str, asyncio.Future] = {}

    async def execute(
        self, key: str, fn: Callable[[], Coroutine[Any, Any, Any]]
    ) -> Any:
        """执行或等待同名 key 的请求。

        如果 key 已经在途，直接等待已有结果；
        否则执行 fn 并让所有等待者共享其结果。
        """
        # 已有在途请求，直接等待
        future = self._in_flight.get(key)
        if future is not None:
            return await future

        # 创建新 future 并注册
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        self._in_flight[key] = future

        try:
            result = await fn()
            # future 可能已被取消（如超时），此时 set_result 会抛异常
            if not future.done():
                future.set_result(result)
            return result
        except asyncio.CancelledError:
            future.cancel()
            raise
        except Exception as e:
            if not future.done():
                future.set_exception(e)
            raise
        finally:
            self._in_flight.pop(key, None)

    @property
    def in_flight_count(self) -> int:
        """当前在途请求数。"""
        return len(self._in_flight)


# 全局单例
tmdb_single_flight = SingleFlight()

__all__ = ["SingleFlight", "tmdb_single_flight"]