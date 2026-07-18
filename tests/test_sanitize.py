"""日志脱敏工具函数测试。"""
import importlib
import sys
import unittest


class TestSanitize(unittest.TestCase):
    """验证 sanitize 工具函数行为。"""

    def setUp(self):
        """确保从真实文件加载 utils.sanitize，不受其他测试污染。"""
        project_root = "/home/hermes/projects/tmdbapi"
        if project_root not in sys.path:
            sys.path.insert(0, project_root)
        # 移除可能被其他测试 mock 的模块
        if "utils.sanitize" in sys.modules:
            del sys.modules["utils.sanitize"]
        from utils.sanitize import sanitize_params, sanitize_repr
        self.sanitize_params = sanitize_params
        self.sanitize_repr = sanitize_repr

    def test_sanitize_params_masks_api_key(self):
        """sanitize_params 应脱敏 api_key 参数。"""
        result = self.sanitize_params({"api_key": "abc123secret", "query": "hello"})
        self.assertEqual(result["api_key"], "ab********et")
        self.assertEqual(result["query"], "hello")

    def test_sanitize_params_masks_token(self):
        """sanitize_params 应脱敏 token 参数。"""
        result = self.sanitize_params({"token": "my-secret-token-12345", "page": "1"})
        self.assertEqual(result["token"], "my*****************45")
        self.assertEqual(result["page"], "1")

    def test_sanitize_params_masks_access_token(self):
        """sanitize_params 应脱敏 access_token 参数。"""
        result = self.sanitize_params({"access_token": "eyJhbGciOiJIUzI1NiJ9.test"})
        # len=27  ->  first 2 + 23 stars + last 2
        self.assertEqual(result["access_token"], "ey*********************st")

    def test_sanitize_params_short_value(self):
        """短值（<=4字符）应全部脱敏。"""
        result = self.sanitize_params({"api_key": "ab"})
        self.assertEqual(result["api_key"], "**")

    def test_sanitize_params_does_not_modify_original(self):
        """sanitize_params 不应修改原字典。"""
        original = {"api_key": "secret123", "query": "hello"}
        self.sanitize_params(original)
        self.assertEqual(original["api_key"], "secret123")

    def test_sanitize_params_empty_dict(self):
        """空字典应返回空字典。"""
        result = self.sanitize_params({})
        self.assertEqual(result, {})

    def test_sanitize_repr_masks_api_key_in_url(self):
        """sanitize_repr 应脱敏异常 repr 中 URL 的 api_key。"""
        result = self.sanitize_repr(
            ValueError("https://api.tmdb.org/3/movie/1?api_key=secret123&query=hello")
        )
        self.assertIn("api_key=***masked***", result)
        self.assertNotIn("secret123", result.replace("***masked***", ""))

    def test_sanitize_repr_masks_token_in_url(self):
        """sanitize_repr 应脱敏异常 repr 中 URL 的 token。"""
        result = self.sanitize_repr(
            ConnectionError("connection to https://api.example.com?token=abc123xyz refused")
        )
        self.assertIn("token=***masked***", result)
        self.assertNotIn("abc123xyz", result.replace("***masked***", ""))

    def test_sanitize_repr_no_url(self):
        """异常不含 URL 时，sanitize_repr 应原样返回。"""
        result = self.sanitize_repr(RuntimeError("something went wrong"))
        self.assertIn("something went wrong", result)

    def test_sanitize_repr_preserves_non_sensitive_params(self):
        """非敏感参数不应被脱敏。"""
        result = self.sanitize_repr(
            ValueError("https://api.example.com/?query=hello&page=1")
        )
        self.assertIn("query=hello", result)
        self.assertIn("page=1", result)

    def test_sanitize_repr_keeps_endpoint_info(self):
        """关键诊断字段保留，同时脱敏普通文本中的秘密。"""
        result = self.sanitize_repr(
            ValueError("endpoint=movie/1 status_code=404 api_key=secret123")
        )
        self.assertIn("endpoint=movie/1", result)
        self.assertIn("status_code=404", result)
        self.assertIn("api_key=***masked***", result)
        self.assertNotIn("secret123", result)


if __name__ == "__main__":
    unittest.main()