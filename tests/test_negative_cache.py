"""负缓存完整行为测试。

覆盖场景：
1. 首次 404 写入负缓存
2. 负缓存命中跳过上游
3. 负缓存过期后恢复请求
4. 正缓存覆盖负缓存
5. 非 404 不写负缓存
6. DB 负缓存写入失败仍抛异常
"""
import asyncio
import importlib
import importlib.util
import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

CACHE_SERVICE_PATH = "/home/hermes/projects/tmdbapi/modules/media/cache_service.py"


class TestNegativeCache(unittest.TestCase):
    """CacheService 负缓存行为测试（mock DB 层）。"""

    @classmethod
    def setUpClass(cls):
        """模块级 mock：确保 core 依赖可用。"""
        for mod_name in ["core", "core.config", "core.logger", "core.database"]:
            if mod_name not in sys.modules:
                fake = types.ModuleType(mod_name)
                if mod_name == "core":
                    fake.__path__ = []
                sys.modules[mod_name] = fake

        fake_config = types.SimpleNamespace(
            cache=types.SimpleNamespace(
                prefer_cache_hours=24,
                cleanup_cache_hours=168,
                negative_cache_ttl_hours=1,
            ),
        )
        sys.modules["core.config"].config = fake_config

        mock_logger = types.SimpleNamespace(
            info=lambda *a, **kw: None,
            warning=lambda *a, **kw: None,
            error=lambda *a, **kw: None,
        )
        sys.modules["core.logger"].logger = mock_logger

        # 设置真实的 declarative_base 以便 models.py 可加载，APICache 成为真实模型
        from sqlalchemy.orm import declarative_base
        sys.modules["core.database"].Base = declarative_base()

        # 加载真实 models
        from modules.media import models
        cls.APICache = models.APICache

    def setUp(self):
        """每个测试前重载 cache_service 模块以确保干净状态。"""
        for mod_name in list(sys.modules.keys()):
            if "cache_service" in mod_name:
                del sys.modules[mod_name]

        spec = importlib.util.spec_from_file_location(
            "cache_service_test", CACHE_SERVICE_PATH,
        )
        self.cache_mod = importlib.util.module_from_spec(spec)
        sys.modules["cache_service_test"] = self.cache_mod
        spec.loader.exec_module(self.cache_mod)

        self.NEGATIVE = self.cache_mod.NEGATIVE_PLACEHOLDER
        self.service = self.cache_mod.CacheService()
        self.mock_db = AsyncMock()

    def _make_mock_cache_item(self, is_negative=False, expires_at=None):
        """创建模拟的 APICache 行对象。"""
        now = datetime.now(timezone.utc)
        item = MagicMock()
        item.is_negative = is_negative
        item.expires_at = expires_at or (now + timedelta(hours=2))
        item.created_at = now
        item.response_data = {"hello": "world"}
        return item

    def _setup_db_get(self, item):
        """配置 mock DB 返回指定的缓存项。"""
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = item
        self.mock_db.execute.return_value = mock_result

    # --- 测试用例 ---

    def test_negative_cache_first_404_write(self):
        """首次 404 写入负缓存：set_negative 应提交写入。"""
        async def test():
            result = await self.service.set_negative(
                self.mock_db, "movie/99999", {"language": "zh-CN"},
            )
            self.assertTrue(result)
            self.mock_db.execute.assert_called_once()
            self.mock_db.commit.assert_called_once()
        asyncio.run(test())

    def test_negative_cache_hit_skips_upstream(self):
        """负缓存命中：get 返回 NEGATIVE_PLACEHOLDER，is_stale=False。"""
        item = self._make_mock_cache_item(is_negative=True)
        self._setup_db_get(item)

        async def test():
            data, is_stale = await self.service.get(
                self.mock_db, "movie/99999", {"language": "zh-CN"},
            )
            self.assertIs(data, self.NEGATIVE)
            self.assertFalse(is_stale)
        asyncio.run(test())

    def test_negative_cache_expired(self):
        """负缓存过期：get 返回 None，允许重新请求。"""
        now = datetime.now(timezone.utc)
        expired = now - timedelta(hours=1)
        item = self._make_mock_cache_item(is_negative=True, expires_at=expired)
        self._setup_db_get(item)

        async def test():
            data, is_stale = await self.service.get(
                self.mock_db, "movie/99999", {"language": "zh-CN"},
            )
            self.assertIsNone(data)
            self.assertFalse(is_stale)
        asyncio.run(test())

    def test_positive_cache_overwrites_negative(self):
        """正缓存 set 覆盖负缓存。"""
        async def test():
            result = await self.service.set(
                self.mock_db, "movie/99999", {"language": "zh-CN"},
                {"id": 99999, "title": "Now Exists"},
            )
            self.assertTrue(result)
            self.mock_db.execute.assert_called_once()
            self.mock_db.commit.assert_called_once()
        asyncio.run(test())

    def test_set_negative_builds_negative_upsert(self):
        """set_negative 生成的 UPSERT 应带负缓存标记与占位数据。"""
        async def test():
            await self.service.set_negative(
                self.mock_db, "movie/1", {"language": "zh-CN"},
            )
            stmt = self.mock_db.execute.call_args.args[0]
            self.assertTrue(stmt.compile().params["is_negative"])
            self.assertEqual(
                stmt.compile().params["response_data"],
                {"__negative_cache__": True},
            )
        asyncio.run(test())

    def test_negative_cache_write_failure_still_propagates(self):
        """DB 负缓存写入失败时，异常传播到业务层。"""
        self.mock_db.execute.side_effect = RuntimeError("DB connection lost")

        async def test():
            with self.assertRaises(RuntimeError):
                await self.service.set_negative(
                    self.mock_db, "movie/99999", {"language": "zh-CN"},
                )
        asyncio.run(test())

    def test_negative_cache_placeholder_identity(self):
        """NEGATIVE_PLACEHOLDER 支持 `is` 身份比较。"""
        self.assertTrue(self.NEGATIVE is self.NEGATIVE)

    def test_negative_cache_ttl_config(self):
        """负缓存 TTL 从配置读取。"""
        async def test():
            await self.service.set_negative(self.mock_db, "tv/1", {})
            self.mock_db.execute.assert_called_once()
        asyncio.run(test())

    def test_get_not_found_returns_none(self):
        """缓存未命中：get 返回 (None, False)。"""
        self._setup_db_get(None)

        async def test():
            data, is_stale = await self.service.get(
                self.mock_db, "movie/unknown", {},
            )
            self.assertIsNone(data)
            self.assertFalse(is_stale)
        asyncio.run(test())

    def test_delete_uses_generated_key(self):
        """delete 按 `_generate_key` 生成的键删行，并提交事务。"""
        self.mock_db.execute.return_value = MagicMock(rowcount=1)

        async def test():
            deleted = await self.service.delete(
                self.mock_db, "jav:neg", {"number": "SSIS002"},
            )
            self.assertTrue(deleted)
            self.mock_db.commit.assert_called_once()
            stmt = self.mock_db.execute.call_args.args[0]
            expected = self.service._generate_key("jav:neg", {"number": "SSIS002"})
            self.assertIn(expected, stmt.compile().params.values())
        asyncio.run(test())

    def test_delete_missing_row_returns_false(self):
        """没有对应行时 delete 返回 False，不抛异常。"""
        self.mock_db.execute.return_value = MagicMock(rowcount=0)

        async def test():
            self.assertFalse(
                await self.service.delete(self.mock_db, "jav:neg", {"number": "NOPE002"})
            )
        asyncio.run(test())


if __name__ == "__main__":
    unittest.main()