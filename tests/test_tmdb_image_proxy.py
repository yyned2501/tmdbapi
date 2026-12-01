"""`/t/p/{size}/{file_path}` 普通 TMDB 图片兜底转发测试（不触网、不连库）。

覆盖：
- 普通海报路径 → 200 `image/jpeg`，转发到 image.tmdb.org（打桩，不真连外网）
- JAV 命名空间仍走 metatube 分支（未被破坏）
- 尺寸白名单 / 路径注入 / 绝对路径 → 404 且不命中上游
- 上游 404 → 404，且不写任何缓存（尤其不污染 JAV 键空间）
- 上游非 image/* → 拒绝
- 上游不可达 → 502
- HEAD → 200 且无 body，但仍回 Content-Length
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.v1 import image_proxy, jav_proxy
from api.v1.jav_proxy import router as jav_image_router
from core.database import get_session
from core.tmdb_image_client import build_image_url
from modules.scrapers.jav import id_map as jav_id_map
from modules.scrapers.jav import settings as jav_settings_mod

AVATAR_PATH = "yTapYDvTQgxKUdilCYXRrGfpofj.jpg"
JAV_TMDB_ID = 101_000_477


class FakeUpstream:
    """假的上游图片响应（httpx.Response 的最小替身）。"""

    def __init__(self, status_code: int, content_type: str, body: bytes) -> None:
        self.status_code = status_code
        self.headers = {"content-type": content_type, "content-length": str(len(body))}
        self._body = body

    async def aiter_bytes(self):
        yield self._body


class FakeImageClient:
    """假的 TMDB 图片客户端，记录每次要请求的 URL。"""

    def __init__(self) -> None:
        self.calls: List[str] = []
        self.status_code = 200
        self.content_type = "image/jpeg"
        self.body = b"\xff\xd8\xff\xe0-tmdb-jpeg-bytes"
        self.error: Optional[Exception] = None

    @asynccontextmanager
    async def stream(self, url: str):
        self.calls.append(url)
        if self.error is not None:
            raise self.error
        yield FakeUpstream(self.status_code, self.content_type, self.body)


class FakeJavUpstream:
    """假 metatube 图片响应。"""

    def __init__(self) -> None:
        self.status_code = 200
        self.headers = {"content-type": "image/jpeg"}

    async def aiter_bytes(self):
        yield b"jav-jpeg-bytes"


class FakeMetaTube:
    def __init__(self) -> None:
        self.image_calls: List[tuple] = []

    @asynccontextmanager
    async def stream_image(
        self, kind: str, provider: str, provider_id: str, cover_url: str
    ):
        self.image_calls.append((kind, provider, provider_id, cover_url))
        yield FakeJavUpstream()


class Harness(SimpleNamespace):
    """测试夹具容器。"""


@pytest.fixture()
def harness(monkeypatch) -> Harness:
    image_client = FakeImageClient()
    meta = FakeMetaTube()
    jav_row = SimpleNamespace(
        number="ABP-477",
        tmdb_id=JAV_TMDB_ID,
        provider="FANZA",
        provider_id="abp00477",
        cover_url="https://pics.dmm.co.jp/x/abp00477pl.jpg",
    )

    async def fake_get_by_tmdb_id(db, tmdb_id: int):
        return jav_row if tmdb_id == JAV_TMDB_ID else None

    def fake_cache_set(*args, **kwargs):
        raise AssertionError("图片转发不允许写 api_cache")

    state = Harness(image_client=image_client, meta=meta, cache_writes=[])

    # 先取一份原始配置快照，再打桩，避免 lambda 递归调用自身（测试必须自带开关，
    # 不能依赖 config/config.toml 的生产值）
    jav_settings_snapshot = jav_settings_mod.jav_settings().__dict__.copy()
    jav_settings_snapshot["enabled"] = True

    monkeypatch.setattr(image_proxy, "tmdb_image_client", image_client)
    monkeypatch.setattr(jav_proxy, "metatube_client", meta)
    monkeypatch.setattr(jav_id_map, "get_by_tmdb_id", fake_get_by_tmdb_id)
    monkeypatch.setattr(
        jav_settings_mod,
        "jav_settings",
        lambda: SimpleNamespace(**jav_settings_snapshot),
    )
    # 兜底：任何路径都不许写缓存（含 JAV 的 `jav:neg` 键空间）
    from modules.media.cache_service import cache_service

    monkeypatch.setattr(cache_service, "set", fake_cache_set)
    monkeypatch.setattr(cache_service, "set_negative", fake_cache_set)
    return state


@pytest.fixture()
def client(harness: Harness) -> TestClient:
    app = FastAPI()
    app.include_router(jav_image_router)
    app.dependency_overrides[get_session] = lambda: None
    return TestClient(app)


class TestUrlBuilder:
    """纯函数：只允许拼出固定 host 的合法路径。"""

    def test_normal_poster(self) -> None:
        assert (
            build_image_url("w500", AVATAR_PATH)
            == f"https://image.tmdb.org/t/p/w500/{AVATAR_PATH}"
        )

    @pytest.mark.parametrize(
        "size",
        [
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
        ],
    )
    def test_whitelisted_sizes(self, size: str) -> None:
        assert build_image_url(size, AVATAR_PATH) is not None

    @pytest.mark.parametrize(
        "size", ["w999", "w501", "", "original/../", "W500", "w500?x=1"]
    )
    def test_size_not_whitelisted(self, size: str) -> None:
        assert build_image_url(size, AVATAR_PATH) is None

    @pytest.mark.parametrize(
        "file_path",
        [
            "../../etc/passwd",
            "..%2f..%2fetc/passwd",
            "%2e%2e/%2e%2e/etc/passwd",
            "/t/p/w500/abc.jpg",
            "//evil.com/abc.jpg",
            "http://evil.com/abc.jpg",
            "https://evil.com/abc.jpg",
            "evil.com:pwd@image.tmdb.org/abc.jpg",
            "a//b.jpg",
            "abc.jpg?x=1",
            "abc.jpg#frag",
            "abc",  # 无扩展名
            "abc.exe.",  # 无扩展名
            "",
            "../abc.jpg",
            "abc/../../x.jpg",
        ],
    )
    def test_path_injections_rejected(self, file_path: str) -> None:
        assert build_image_url("w500", file_path) is None

    def test_host_is_always_fixed(self) -> None:
        url = build_image_url("original", "nested/abc.webp")
        assert url is not None and url.startswith(
            "https://image.tmdb.org/t/p/original/"
        )


class TestForwardRoute:
    """非 jav/ 路径 → image.tmdb.org 流式转发。"""

    def test_poster_forwarded(self, client, harness) -> None:
        response = client.get(f"/t/p/w500/{AVATAR_PATH}")

        assert response.status_code == 200
        assert response.headers["content-type"] == "image/jpeg"
        assert response.headers["content-length"] == str(len(harness.image_client.body))
        assert response.content == harness.image_client.body
        assert harness.image_client.calls == [
            f"https://image.tmdb.org/t/p/w500/{AVATAR_PATH}"
        ]
        # 没走 metatube
        assert harness.meta.image_calls == []

    def test_original_size_forwarded(self, client, harness) -> None:
        response = client.get("/t/p/original/abc123.png")

        assert response.status_code == 200
        assert harness.image_client.calls == [
            "https://image.tmdb.org/t/p/original/abc123.png"
        ]

    def test_head_returns_headers_without_body(self, client, harness) -> None:
        response = client.head(f"/t/p/w500/{AVATAR_PATH}")

        assert response.status_code == 200
        assert response.headers["content-type"] == "image/jpeg"
        assert response.headers["content-length"] == str(len(harness.image_client.body))
        assert response.content == b""

    def test_size_not_whitelisted_404(self, client, harness) -> None:
        response = client.get("/t/p/w999/abc.jpg")

        assert response.status_code == 404
        assert harness.image_client.calls == []

    def test_parent_traversal_404(self, client, harness) -> None:
        # 用百分号编码，避免 httpx 在客户端就把 `..` 规整掉
        response = client.get("/t/p/w500/..%2F..%2Fetc%2Fpasswd")

        assert response.status_code == 404
        assert harness.image_client.calls == []

    def test_double_slash_same_as_single(self, client, harness) -> None:
        """SA 把 TMDB 的 `/` 前导符与 `/t/p/{size}/` 叠成 `//`，必须与单斜杠等价。"""
        response = client.get(f"/t/p/w500//{AVATAR_PATH}")

        assert response.status_code == 200
        assert response.headers["content-type"] == "image/jpeg"
        assert response.content == harness.image_client.body
        # 归一化后的上游地址与单斜杠完全一致（不存在 `w500//` 这种路径）
        assert harness.image_client.calls == [
            f"https://image.tmdb.org/t/p/w500/{AVATAR_PATH}"
        ]

    @pytest.mark.parametrize(
        "url",
        [
            "/t/p/w500//..%2F..%2Fetc%2Fpasswd",
            "/t/p/w500/http:%2F%2Fevil.com/x.jpg",
            "/t/p/w500/a//b.jpg",  # 内部双斜杠：归一化只动首尾，内部仍拒绝
            "/t/p/w999//x.jpg",  # size 白名单外
        ],
    )
    def test_guardrails_still_reject_after_normalization(
        self, client, harness, url: str
    ) -> None:
        """入口归一化不得放宽任何安全护栏——这些路径必须 404 且不触上游。"""
        response = client.get(url)

        assert response.status_code == 404
        assert harness.image_client.calls == []

    def test_leading_slash_stripped_cannot_change_host(self, client, harness) -> None:
        """前导 `/` 归一化后只剩嵌套相对路径，host 仍写死 image.tmdb.org（不会变开放代理）。"""
        client.get("/t/p/w500//t/p/w500/abc.jpg")

        assert harness.image_client.calls == [
            "https://image.tmdb.org/t/p/w500/t/p/w500/abc.jpg"
        ]

    def test_upstream_404_maps_to_404_without_cache_write(
        self, client, harness
    ) -> None:
        harness.image_client.status_code = 404
        harness.image_client.content_type = "text/plain"
        response = client.get(f"/t/p/w500/{AVATAR_PATH}")

        assert response.status_code == 404
        assert harness.image_client.calls  # 确实问过上游

    def test_non_image_content_type_rejected(self, client, harness) -> None:
        harness.image_client.content_type = "text/html; charset=utf-8"
        response = client.get(f"/t/p/w500/{AVATAR_PATH}")

        assert response.status_code == 404

    def test_upstream_unreachable_502(self, client, harness) -> None:
        harness.image_client.error = RuntimeError("connect timeout")
        response = client.get(f"/t/p/w500/{AVATAR_PATH}")

        assert response.status_code == 502

    def test_upstream_5xx_502(self, client, harness) -> None:
        harness.image_client.status_code = 503
        response = client.get(f"/t/p/w500/{AVATAR_PATH}")

        assert response.status_code == 502

    def test_client_headers_not_forwarded(self, client, harness) -> None:
        client.get(
            f"/t/p/w500/{AVATAR_PATH}",
            headers={"Authorization": "Bearer secret-token", "Cookie": "sid=1"},
        )

        # 客户端接口只接受 URL，授权头无从透传（结构上不可能泄漏）
        assert harness.image_client.calls == [
            f"https://image.tmdb.org/t/p/w500/{AVATAR_PATH}"
        ]


class TestJavBranchIntact:
    """`jav/` 命名空间不受影响，仍走 metatube。"""

    def test_jav_poster_still_streamed(self, client, harness) -> None:
        response = client.get(f"/t/p/original/jav/{JAV_TMDB_ID}/poster.jpg")

        assert response.status_code == 200
        assert response.content == b"jav-jpeg-bytes"
        assert harness.meta.image_calls[0][0] == "poster"
        # 完全没碰 TMDB 图片转发
        assert harness.image_client.calls == []

    def test_jav_backdrop_still_streamed(self, client, harness) -> None:
        response = client.get(f"/t/p/w500/jav/{JAV_TMDB_ID}/backdrop.jpg")

        assert response.status_code == 200
        assert harness.meta.image_calls[0][0] == "backdrop"
        assert harness.image_client.calls == []
