"""日志脱敏工具函数。

用于在记录日志时隐藏 api_key、Authorization token 等敏感信息。
"""
from typing import Any, Dict
import re

# 需要脱敏的参数名（全小写匹配）
_SENSITIVE_PARAMS = frozenset({
    "api_key",
    "apikey",
    "token",
    "access_token",
    "secret",
})

# URL 查询参数脱敏正则
_QUERY_PARAM_RE = re.compile(
    r'([?&\s])(' + '|'.join(_SENSITIVE_PARAMS) + r')=([^&\s]+)',
    re.IGNORECASE,
)


def _mask_value(value: Any) -> str:
    """将值脱敏为前2后2加星号的形式。"""
    s = str(value)
    if len(s) <= 4:
        return "*" * len(s)
    return s[:2] + "*" * (len(s) - 4) + s[-2:]


def sanitize_params(params: Dict[str, Any]) -> Dict[str, Any]:
    """脱敏请求参数字典中的秘密字段，返回新字典（不修改原字典）。

    >>> sanitize_params({"api_key": "abc123", "query": "hello"})
    {'api_key': 'ab****23', 'query': 'hello'}
    """
    safe = {}
    for k, v in params.items():
        if k.lower() in _SENSITIVE_PARAMS:
            safe[k] = _mask_value(v)
        else:
            safe[k] = v
    return safe


def sanitize_repr(exc: Exception) -> str:
    """安全的异常 repr，对 URL 字符串中的敏感查询参数进行脱敏。

    处理 httpx.HTTPStatusError 等异常 repr 中可能包含的 API key 等秘密。
    """
    raw = repr(exc)
    return _QUERY_PARAM_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2)}=***masked***",
        raw,
    )