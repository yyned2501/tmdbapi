"""测试模块导入是否正常。

验证修复后的 NEGATIVE_PLACEHOLDER 可正常导入。
"""
import sys
import types
import unittest
from unittest.mock import MagicMock


class TestModuleImport(unittest.TestCase):
    """验证核心模块可正常导入。"""

    def setUp(self):
        """确保干净的导入环境。"""
        mods_to_clean = [m for m in sys.modules if "cache_service" in m or "sanitize" in m]
        for m in mods_to_clean:
            del sys.modules[m]

        project_root = "/home/hermes/projects/tmdbapi"
        if project_root not in sys.path:
            sys.path.insert(0, project_root)

    def _prepare_core_env(self):
        """准备 cache_service 导入所需的 core 依赖。"""
        if "core" not in sys.modules:
            mock_core = types.ModuleType("core")
            mock_core.__path__ = []
            sys.modules["core"] = mock_core

        if "core.config" not in sys.modules:
            cfg_mod = types.ModuleType("core.config")
            cfg_mod.config = types.SimpleNamespace(
                cache=types.SimpleNamespace(
                    prefer_cache_hours=24,
                    cleanup_cache_hours=168,
                    negative_cache_ttl_hours=1,
                ),
            )
            sys.modules["core.config"] = cfg_mod

        if "core.logger" not in sys.modules:
            log_mod = types.ModuleType("core.logger")
            log_mod.logger = MagicMock()
            sys.modules["core.logger"] = log_mod

        if "core.database" not in sys.modules:
            from sqlalchemy.orm import declarative_base
            db_mod = types.ModuleType("core.database")
            db_mod.Base = declarative_base()
            sys.modules["core.database"] = db_mod

    def test_negative_placeholder_import(self):
        """NEGATIVE_PLACEHOLDER 应从 cache_service 模块级成功导入。"""
        self._prepare_core_env()
        from modules.media.cache_service import NEGATIVE_PLACEHOLDER, cache_service

        self.assertIsNotNone(NEGATIVE_PLACEHOLDER)
        self.assertEqual(repr(NEGATIVE_PLACEHOLDER), "NEGATIVE_PLACEHOLDER")
        self.assertTrue(NEGATIVE_PLACEHOLDER is NEGATIVE_PLACEHOLDER)
        self.assertEqual(NEGATIVE_PLACEHOLDER._FOR_DB, {"__negative_cache__": True})

    def test_sanitize_import(self):
        """sanitize 工具函数可正常导入。"""
        from utils.sanitize import sanitize_params, sanitize_repr

        result = sanitize_params({"api_key": "abc123", "query": "hello"})
        self.assertEqual(result["api_key"], "ab**23")
        self.assertEqual(result["query"], "hello")

        sanitized = sanitize_repr(ValueError("url?api_key=secret123"))
        self.assertIn("api_key=***masked***", sanitized)


if __name__ == "__main__":
    unittest.main()