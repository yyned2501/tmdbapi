"""JAV 接入配置读取（唯一入口）。

所有 `[jav]` 段配置都必须经过本模块读取，便于测试替换与缺省值兜底。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from core.config import config

# 缺省值：与 config/default.toml 的 [jav] 段保持一致
_DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "metatube_base": "http://192.168.31.10:20001",
    "search_timeout_seconds": 25.0,
    "detail_timeout_seconds": 30.0,
    "image_timeout_seconds": 30.0,
    "id_segment_start": 100_000_000,
    "id_segment_size": 1_000_000,
}


@dataclass(frozen=True)
class JavSettings:
    """JAV 接入的全部可配置项。"""

    enabled: bool
    metatube_base: str
    search_timeout_seconds: float
    detail_timeout_seconds: float
    image_timeout_seconds: float
    id_segment_start: int
    id_segment_size: int


def _read(name: str) -> Any:
    """读取单个配置项，缺失时回退缺省值。"""
    section = getattr(config, "jav", None)
    if section is None:
        return _DEFAULTS[name]
    value = getattr(section, name, None)
    return _DEFAULTS[name] if value is None else value


def jav_settings() -> JavSettings:
    """返回当前生效的 JAV 配置快照。"""
    return JavSettings(
        enabled=bool(_read("enabled")),
        metatube_base=str(_read("metatube_base")).rstrip("/"),
        search_timeout_seconds=float(_read("search_timeout_seconds")),
        detail_timeout_seconds=float(_read("detail_timeout_seconds")),
        image_timeout_seconds=float(_read("image_timeout_seconds")),
        id_segment_start=int(_read("id_segment_start")),
        id_segment_size=int(_read("id_segment_size")),
    )


__all__ = ["JavSettings", "jav_settings"]
