"""单飞（Single-Flight）测试。"""
import asyncio
import unittest

from core.single_flight import SingleFlight


class TestSingleFlight(unittest.TestCase):
    """验证 SingleFlight 的请求合并行为。"""

    def test_basic_execution(self):
        """基本执行：fn 应被调用并返回结果。"""
        sf = SingleFlight()

        async def test():
            result = await sf.execute("key", lambda: _fake(42))
            self.assertEqual(result, 42)

        asyncio.run(test())

    def test_concurrent_same_key_only_calls_fn_once(self):
        """同一 key 的并发请求只调用一次 fn。"""
        sf = SingleFlight()
        call_count = 0

        async def slow_fn():
            nonlocal call_count
            call_count += 1
            await asyncio.sleep(0.05)
            return "done"

        async def test():
            results = await asyncio.gather(
                sf.execute("same", slow_fn),
                sf.execute("same", slow_fn),
                sf.execute("same", slow_fn),
            )
            self.assertEqual(results, ["done", "done", "done"])
            self.assertEqual(call_count, 1)  # 只执行一次

        asyncio.run(test())

    def test_different_keys_call_fn_separately(self):
        """不同 key 各自独立执行。"""
        sf = SingleFlight()
        call_count = 0

        async def fn(key):
            nonlocal call_count
            call_count += 1
            await asyncio.sleep(0.02)
            return key

        async def test():
            results = await asyncio.gather(
                sf.execute("a", lambda: fn("a")),
                sf.execute("b", lambda: fn("b")),
                sf.execute("c", lambda: fn("c")),
            )
            self.assertEqual(set(results), {"a", "b", "c"})
            self.assertEqual(call_count, 3)

        asyncio.run(test())

    def test_exception_propagates_to_all_waiters(self):
        """fn 抛异常时，所有等待者都收到异常。"""
        sf = SingleFlight()

        async def failing_fn():
            raise ValueError("boom")

        async def test():
            with self.assertRaises(ValueError):
                await sf.execute("bad", failing_fn)

        asyncio.run(test())

    def test_sequential_execution_reuses_no_cache(self):
        """顺序执行同一 key 应每次都调用 fn（只合并并发，不缓存结果）。"""
        sf = SingleFlight()
        call_count = 0

        async def fn():
            nonlocal call_count
            call_count += 1
            return call_count

        async def test():
            r1 = await sf.execute("seq", fn)
            r2 = await sf.execute("seq", fn)
            self.assertEqual(r1, 1)
            self.assertEqual(r2, 2)
            self.assertEqual(call_count, 2)

        asyncio.run(test())

    def test_in_flight_count(self):
        """在途请求计数正确。"""
        sf = SingleFlight()

        async def slow():
            await asyncio.sleep(0.1)
            return "ok"

        async def test():
            async def check_in_flight():
                await asyncio.sleep(0.01)
                self.assertEqual(sf.in_flight_count, 1)

            await asyncio.gather(
                sf.execute("key", slow),
                check_in_flight(),
            )
            self.assertEqual(sf.in_flight_count, 0)

        asyncio.run(test())

    def test_error_cleans_up_in_flight(self):
        """异常后 in_flight 应清理干净。"""
        sf = SingleFlight()

        async def fail():
            raise RuntimeError("fail")

        async def test():
            with self.assertRaises(RuntimeError):
                await sf.execute("err", fail)
            self.assertEqual(sf.in_flight_count, 0)

        asyncio.run(test())


async def _fake(value):
    return value


if __name__ == "__main__":
    unittest.main()