"""JAV `/3` 协议契约与回退行为测试（不触网、不连库）。

覆盖 spec §9 的顺序正确性与契约要点：
- 番号形态 → JAV 结果（id 为 9 位整数、title 以番号开头）
- 非番号形态 → 不调用 metatube，逐字节走官方 TMDB
- `2012` 这类误判词 → metatube 未命中后回退 TMDB，且负缓存生效
- `[jav] enabled=false` → 与改动前一致
- metatube 故障 → 回退 TMDB，不 500
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.v1 import image_proxy, jav_proxy, tmdb_proxy
from api.v1.jav_proxy import router as jav_image_router
from api.v1.tmdb_proxy import router as tmdb_router
from core.database import get_session
from modules.media.cache_service import NEGATIVE_PLACEHOLDER, cache_service
from modules.scrapers.jav import service as jav_service
from modules.scrapers.jav import settings as jav_settings_mod
from modules.scrapers.jav.metatube_client import MetaTubeError

TMDB_SEARCH = {
    "page": 1,
    "results": [{"id": 1003596, "title": "复仇者联盟5", "adult": False}],
    "total_pages": 1,
    "total_results": 17,
}
# spec §12.3：`query=1917` 必须落到 TMDB 真电影《1917》（id=530915），不是 JavBus 的《1917 レズビアン…》
TMDB_1917 = {
    "page": 1,
    "results": [{"id": 530915, "title": "1917", "adult": False}],
    "total_pages": 1,
    "total_results": 1,
}
TMDB_MOVIE = {"id": 1650345, "title": "指尖谋杀", "runtime": 98}
JAV_TMDB_ID = 100_000_001

SSIS_HITS = [
    {
        "id": "ssis00001",
        "number": "SSIS-001",
        "title": "一ヶ月間の禁欲の果てに",
        "provider": "FANZA",
        "cover_url": "https://pics.dmm.co.jp/digital/video/ssis00001/ssis00001pl.jpg",
        "homepage": "https://video.dmm.co.jp/av/content/?id=ssis00001",
        "score": 4.22,
        "release_date": "2021-02-18T00:00:00Z",
        "actors": ["葵つかさ"],
    },
    {
        "id": "ssis001",
        "number": "SSIS-001",
        "title": "同名不同源",
        "provider": "JavBus",
        "cover_url": "https://example.com/x.jpg",
        "score": 0,
        "release_date": "2021-02-19T00:00:00Z",
        "actors": [],
    },
]

SSIS_DETAIL = {
    "id": "ssis00001",
    "number": "SSIS-001",
    "title": "一ヶ月間の禁欲の果てに",
    "summary": "禁欲の末に…",
    "provider": "FANZA",
    "homepage": "https://video.dmm.co.jp/av/content/?id=ssis00001",
    "actors": ["葵つかさ", "乙白さやか"],
    "score": 4.22,
    "runtime": 147,
    "release_date": "2021-02-18T01:00:00Z",
}


class FakeUpstream:
    """假的 metatube 图片响应。"""

    def __init__(self, status_code: int = 200, body: bytes = b"jpeg-bytes") -> None:
        self.status_code = status_code
        self.headers = {"content-type": "image/jpeg"}
        self._body = body

    async def aiter_bytes(self):
        yield self._body


class FakeCache:
    """内存版 cache_service，覆盖 get/set/set_negative 三个入口。"""

    def __init__(self) -> None:
        self.positive: Dict[tuple, Any] = {}
        self.negative: set[tuple] = set()

    @staticmethod
    def _key(endpoint: str, params: Dict[str, Any]) -> tuple:
        return (endpoint, tuple(sorted(params.items())))

    async def get(self, db, endpoint: str, params: Dict[str, Any]):
        key = self._key(endpoint, params)
        if key in self.negative:
            return NEGATIVE_PLACEHOLDER, False
        return self.positive.get(key), False

    async def set(self, db, endpoint: str, params: Dict[str, Any], data: Any) -> bool:
        key = self._key(endpoint, params)
        self.negative.discard(key)
        self.positive[key] = data
        return True

    async def set_negative(self, db, endpoint: str, params: Dict[str, Any]) -> bool:
        key = self._key(endpoint, params)
        self.negative.add(key)
        self.positive.pop(key, None)
        return True


class FakeMetaTube:
    """假的 metatube 客户端，记录全部调用。"""

    def __init__(self) -> None:
        self.results: List[Dict[str, Any]] = []
        self.results_by_query: Optional[Dict[str, List[Dict[str, Any]]]] = None
        self.detail: Dict[str, Any] = {}
        self.error: Optional[Exception] = None
        self.search_calls: List[str] = []
        self.detail_calls: List[tuple] = []
        self.image_calls: List[tuple] = []
        self.image_status = 200

    async def search(self, query: str) -> List[Dict[str, Any]]:
        self.search_calls.append(query)
        if self.error is not None:
            raise self.error
        if self.results_by_query is not None:
            return list(self.results_by_query.get(query, []))
        return list(self.results)

    async def get_movie(self, provider: str, provider_id: str) -> Dict[str, Any]:
        self.detail_calls.append((provider, provider_id))
        if self.error is not None:
            raise self.error
        return dict(self.detail)

    @asynccontextmanager
    async def stream_image(self, kind: str, provider: str, provider_id: str, cover_url: str):
        self.image_calls.append((kind, provider, provider_id, cover_url))
        yield FakeUpstream(status_code=self.image_status)


class FakeIdMap:
    """内存版映射表。"""

    def __init__(self) -> None:
        self.rows: Dict[str, SimpleNamespace] = {}
        self.lookups: List[Any] = []
        self.next_id = JAV_TMDB_ID

    def segment_start(self) -> int:
        return 100_000_000

    def segment_size(self) -> int:
        return 1_000_000

    async def allocate(self, db, *, number, provider=None, provider_id=None, cover_url=None) -> int:
        row = self.rows.get(number)
        if row is not None:
            if not row.cover_url and cover_url:
                row.cover_url = cover_url
            return row.tmdb_id
        row = SimpleNamespace(
            number=number,
            tmdb_id=self.next_id,
            provider=provider,
            provider_id=provider_id,
            cover_url=cover_url,
        )
        self.rows[number] = row
        self.next_id += 1
        return row.tmdb_id

    async def get_by_tmdb_id(self, db, tmdb_id: int):
        self.lookups.append(tmdb_id)
        for row in self.rows.values():
            if row.tmdb_id == tmdb_id:
                return row
        return None

    async def get_by_number(self, db, number: str):
        return self.rows.get(number)


class Harness(SimpleNamespace):
    """测试夹具容器。"""


@pytest.fixture()
def harness(monkeypatch) -> Harness:
    cache = FakeCache()
    meta = FakeMetaTube()
    idm = FakeIdMap()
    state = Harness(
        cache=cache,
        meta=meta,
        id_map=idm,
        tmdb_calls=[],
        # 测试必须自带开关，不能依赖 config/config.toml 的生产止血值（spec §12.5）
        settings=replace(jav_settings_mod.jav_settings(), enabled=True),
    )

    async def fake_tmdb_get(endpoint: str, params=None, headers=None, **kwargs):
        state.tmdb_calls.append(endpoint)
        if endpoint.startswith("search/"):
            if (params or {}).get("query") == "1917":
                return dict(TMDB_1917)
            return dict(TMDB_SEARCH)
        if endpoint == "movie/199999999":
            request = httpx.Request("GET", "https://api.themoviedb.org/3/movie/199999999")
            response = httpx.Response(404, request=request, text="not found")
            raise httpx.HTTPStatusError("404", request=request, response=response)
        return dict(TMDB_MOVIE)

    async def noop_background_sync(data, endpoint):
        return None

    monkeypatch.setattr(cache_service, "get", cache.get)
    monkeypatch.setattr(cache_service, "set", cache.set)
    monkeypatch.setattr(cache_service, "set_negative", cache.set_negative)
    monkeypatch.setattr(jav_service, "metatube_client", meta)
    monkeypatch.setattr(jav_proxy, "metatube_client", meta)
    for name in ("allocate", "get_by_tmdb_id", "get_by_number", "segment_start", "segment_size"):
        monkeypatch.setattr(jav_service.id_map, name, getattr(idm, name))
    monkeypatch.setattr(tmdb_proxy.tmdb_client, "get", fake_tmdb_get)
    monkeypatch.setattr(tmdb_proxy, "background_sync", noop_background_sync)
    monkeypatch.setattr(jav_settings_mod, "jav_settings", lambda: state.settings)
    return state


@pytest.fixture()
def client(harness: Harness) -> TestClient:
    app = FastAPI()
    app.include_router(tmdb_router)
    app.include_router(jav_image_router)
    app.dependency_overrides[get_session] = lambda: None
    return TestClient(app)


def _disable_jav(harness: Harness, monkeypatch) -> None:
    settings = harness.settings
    monkeypatch.setattr(
        jav_settings_mod,
        "jav_settings",
        lambda: SimpleNamespace(**{**settings.__dict__, "enabled": False}),
    )


class TestSearchOrdering:
    """顺序正确性：番号才进 JAV，非番号一律走 TMDB。"""

    def test_number_query_returns_jav_result(self, client, harness) -> None:
        harness.meta.results = SSIS_HITS
        response = client.get("/3/search/movie", params={"query": "SSIS-001"})

        assert response.status_code == 200
        body = response.json()
        assert body["total_results"] == 1
        result = body["results"][0]
        assert result["id"] == JAV_TMDB_ID
        assert result["title"].startswith("SSIS-001")
        assert result["adult"] is True
        assert harness.tmdb_calls == []

    def test_search_multi_also_hooked(self, client, harness) -> None:
        harness.meta.results = SSIS_HITS
        response = client.get("/3/search/multi", params={"query": "SSIS-001"})

        assert response.status_code == 200
        assert response.json()["results"][0]["media_type"] == "movie"

    def test_non_number_query_never_calls_metatube(self, client, harness) -> None:
        response = client.get("/3/search/movie", params={"query": "复仇者联盟"})

        assert response.status_code == 200
        assert response.json()["total_results"] == 17
        assert harness.meta.search_calls == []

    def test_pure_number_false_positive_returns_tmdb(self, client, harness) -> None:
        """spec §12.3 核心：`1917` 即使 metatube 有编号恰为 `1917` 的 JAV，也必须走 TMDB。"""
        harness.meta.results = [{"number": "1917", "provider": "JavBus", "score": 9}]
        response = client.get("/3/search/movie", params={"query": "1917"})

        assert response.status_code == 200
        result = response.json()["results"][0]
        assert result["id"] == 530915
        assert result["adult"] is False
        # 判据在本地就拦住，metatube 一次都不能调
        assert harness.meta.search_calls == []

    @pytest.mark.parametrize(
        "query",
        [
            "1917", "1984", "2001", "2046", "2025", "2012", "300", "1994", "2026",
            "9-1-1", "009-1", "007", "10", "1780s", "2000s", "Q2079903",
        ],
    )
    def test_pure_numbers_never_reach_metatube(self, client, harness, query: str) -> None:
        """纯数字/年代/QID 判为非番号：即使 metatube 会假命中，也不许去查。"""
        harness.meta.results = [{"number": query, "provider": "JavBus", "score": 9}]
        response = client.get("/3/search/movie", params={"query": query})

        assert response.status_code == 200
        body = response.json()
        assert body["total_results"] >= 1
        assert body["results"][0]["adult"] is False
        assert harness.meta.search_calls == []

    def test_letters_with_fuzzy_hit_falls_back_to_tmdb(self, client, harness) -> None:
        """`Adam-12` 有字母 → 算番号形态，但 metatube 只回 `IMBE-012` → 严格自证拒绝后回退 TMDB。"""
        harness.meta.results = [{"number": "IMBE-012", "provider": "JavBus", "score": 1}]
        response = client.get("/3/search/movie", params={"query": "Adam-12"})

        assert response.status_code == 200
        assert response.json()["total_results"] == 17
        assert harness.meta.search_calls == ["Adam-12"]

    def test_pure_number_not_treated_as_fc2(self, client, harness) -> None:
        """裸数字 `4802496` 不得被当 FC2（只有 `FC2-4802496` 才允许降级为纯数字查询）。"""
        harness.meta.results = [{"number": "MYWIFE-4802496", "provider": "MYWIFE", "score": 1}]
        response = client.get("/3/search/movie", params={"query": "4802496"})

        assert response.status_code == 200
        assert response.json()["total_results"] == 17
        assert harness.meta.search_calls == []

    def test_negative_cache_avoids_second_metatube_call(self, client, harness) -> None:
        harness.meta.results = [{"number": "IMBE-012", "provider": "JavBus", "score": 1}]
        client.get("/3/search/movie", params={"query": "Adam-12"})
        client.get("/3/search/movie", params={"query": "Adam-12"})

        assert harness.meta.search_calls == ["Adam-12"]

    def test_enabled_false_behaves_like_before(self, client, harness, monkeypatch) -> None:
        _disable_jav(harness, monkeypatch)
        response = client.get("/3/search/movie", params={"query": "SSIS-001"})

        assert response.status_code == 200
        assert response.json()["total_results"] == 17
        assert harness.meta.search_calls == []

    def test_metatube_failure_falls_back_without_negative_cache(self, client, harness) -> None:
        harness.meta.error = MetaTubeError("connection refused")
        response = client.get("/3/search/movie", params={"query": "SSIS-001"})

        assert response.status_code == 200
        assert response.json()["total_results"] == 17
        # 上游故障不能写负缓存，否则恢复后 1 小时内都查不到
        assert harness.cache.negative == set()

    def test_slash_in_query_does_not_break(self, client, harness) -> None:
        response = client.get("/3/search/movie", params={"query": "SSIS/001"})
        assert response.status_code == 200

    def test_cleaned_candidate_hits(self, client, harness) -> None:
        """`1FFT-036` 原样查不到，清洗后 `FFT-036` 命中。"""
        harness.meta.results_by_query = {
            "1FFT-036": [],
            "FFT-036": [{"number": "FFT-036", "provider": "FANZA", "score": 1}],
        }
        response = client.get("/3/search/movie", params={"query": "1FFT-036"})

        assert response.status_code == 200
        assert harness.meta.search_calls == ["1FFT-036", "FFT-036"]
        assert response.json()["results"][0]["title"].startswith("FFT-036")


class TestIdempotency:
    """同一番号必须永远返回同一 id。"""

    def test_two_requests_same_id(self, client, harness) -> None:
        harness.meta.results = SSIS_HITS
        first = client.get("/3/search/movie", params={"query": "SSIS-001"}).json()
        harness.cache.positive.clear()
        second = client.get("/3/search/movie", params={"query": "SSIS-001"}).json()

        assert first["results"][0]["id"] == second["results"][0]["id"] == JAV_TMDB_ID
        assert len(harness.meta.search_calls) == 2

    def test_detail_uses_same_id(self, client, harness) -> None:
        harness.meta.results = SSIS_HITS
        search_id = client.get("/3/search/movie", params={"query": "SSIS-001"}).json()["results"][0]["id"]
        harness.meta.detail = SSIS_DETAIL
        detail = client.get(f"/3/movie/{search_id}").json()

        assert detail["id"] == search_id


class TestMovieDetail:
    """`/3/movie/{id}` 契约。"""

    def test_detail_by_numeric_id(self, client, harness) -> None:
        harness.meta.detail = SSIS_DETAIL
        harness.id_map.rows["SSIS-001"] = SimpleNamespace(
            number="SSIS-001",
            tmdb_id=JAV_TMDB_ID,
            provider="FANZA",
            provider_id="ssis00001",
            cover_url="https://example.com/cover.jpg",
        )

        body = client.get(f"/3/movie/{JAV_TMDB_ID}").json()

        assert body["id"] == JAV_TMDB_ID
        assert body["title"].startswith("SSIS-001")
        assert body["runtime"] == 147
        assert len(body["credits"]["cast"]) == 2
        assert body["images"]["posters"][0]["file_path"] == f"/jav/{JAV_TMDB_ID}/poster.jpg"
        assert body["poster_path"] == f"/jav/{JAV_TMDB_ID}/poster.jpg"
        assert body["original_language"] == "ja"

    def test_normal_tmdb_id_skips_mapping_table(self, client, harness) -> None:
        body = client.get("/3/movie/1650345").json()

        assert body["id"] == 1650345
        assert harness.id_map.lookups == []
        assert harness.tmdb_calls == ["movie/1650345"]

    def test_detail_includes_alternative_titles_and_translations(self, client, harness) -> None:
        """SA 在 search 路径下靠这两个 append 字段做别名比对，缺了会判识别失败。"""
        harness.meta.detail = SSIS_DETAIL
        harness.id_map.rows["SSIS-001"] = SimpleNamespace(
            number="SSIS-001",
            tmdb_id=JAV_TMDB_ID,
            provider="FANZA",
            provider_id="ssis00001",
            cover_url="https://example.com/cover.jpg",
        )

        body = client.get(
            f"/3/movie/{JAV_TMDB_ID}",
            params={
                "append_to_response": "images,credits,alternative_titles,translations,external_ids",
                "language": "zh",
            },
        ).json()

        alternative_titles = body["alternative_titles"]
        assert alternative_titles["id"] == JAV_TMDB_ID
        assert alternative_titles["titles"], "titles 不能为空"
        assert {"iso_3166_1": "US", "title": "SSIS-001", "type": ""} in alternative_titles["titles"]

        translations = body["translations"]
        assert translations["id"] == JAV_TMDB_ID
        assert translations["translations"], "translations 不能为空"
        ja = translations["translations"][0]
        assert ja["iso_3166_1"] == "JP"
        assert ja["iso_639_1"] == "ja"
        assert ja["data"]["title"] == SSIS_DETAIL["title"]
        assert ja["data"]["overview"] == SSIS_DETAIL["summary"]
        assert ja["data"]["runtime"] == 147

    def test_unknown_large_id_falls_back_to_tmdb_404(self, client, harness) -> None:
        response = client.get("/3/movie/199999999")

        assert response.status_code == 404
        assert harness.tmdb_calls == ["movie/199999999"]

    def test_non_numeric_id_debug_path(self, client, harness) -> None:
        """`movie/SSIS-001`：先搜索分配 id，再返回详情。"""
        harness.meta.results = SSIS_HITS
        harness.meta.detail = SSIS_DETAIL

        body = client.get("/3/movie/SSIS-001").json()

        assert body["id"] == JAV_TMDB_ID
        assert body["title"].startswith("SSIS-001")


class TestImageRoute:
    """`/t/p/{size}/jav/{id}/{poster|backdrop}.jpg` 流式转发。"""

    def _seed(self, harness: Harness) -> None:
        harness.id_map.rows["SSIS-001"] = SimpleNamespace(
            number="SSIS-001",
            tmdb_id=JAV_TMDB_ID,
            provider="FANZA",
            provider_id="ssis00001",
            cover_url="https://pics.dmm.co.jp/x/ssis00001pl.jpg",
        )

    def test_poster_streamed_with_url_param(self, client, harness) -> None:
        self._seed(harness)
        response = client.get(f"/t/p/original/jav/{JAV_TMDB_ID}/poster.jpg")

        assert response.status_code == 200
        assert response.headers["content-type"] == "image/jpeg"
        assert response.headers["cache-control"] == "public, max-age=604800"
        assert response.content == b"jpeg-bytes"
        kind, provider, provider_id, cover_url = harness.meta.image_calls[0]
        assert (kind, provider, provider_id) == ("poster", "FANZA", "ssis00001")
        assert cover_url.startswith("https://pics.dmm.co.jp/")

    def test_backdrop_uses_thumb_endpoint(self, client, harness) -> None:
        self._seed(harness)
        response = client.get(f"/t/p/w500/jav/{JAV_TMDB_ID}/backdrop.jpg")

        assert response.status_code == 200
        assert harness.meta.image_calls[0][0] == "backdrop"

    def test_head_returns_headers_without_body(self, client, harness) -> None:
        """`curl -sI` 走 HEAD，必须 200 且只回头。"""
        self._seed(harness)
        response = client.head(f"/t/p/original/jav/{JAV_TMDB_ID}/poster.jpg")

        assert response.status_code == 200
        assert response.headers["content-type"] == "image/jpeg"
        assert response.headers["cache-control"] == "public, max-age=604800"

    def test_non_jav_path_forwarded_to_tmdb_not_metatube(self, client, harness, monkeypatch) -> None:
        """非 `jav/` 路径不进 metatube，改走 image.tmdb.org 兜底转发（详见 test_tmdb_image_proxy.py）。"""
        calls: List[str] = []

        @asynccontextmanager
        async def fake_stream(url: str):
            calls.append(url)
            yield FakeUpstream(status_code=404)

        monkeypatch.setattr(image_proxy, "tmdb_image_client", SimpleNamespace(stream=fake_stream))
        response = client.get("/t/p/original/abc123.jpg")

        assert response.status_code == 404
        assert calls == ["https://image.tmdb.org/t/p/original/abc123.jpg"]
        assert harness.meta.image_calls == []

    def test_unknown_id_404(self, client, harness) -> None:
        response = client.get("/t/p/original/jav/123456789/poster.jpg")
        assert response.status_code == 404

    def test_upstream_error_404(self, client, harness) -> None:
        self._seed(harness)
        harness.meta.image_status = 404
        response = client.get(f"/t/p/original/jav/{JAV_TMDB_ID}/poster.jpg")
        assert response.status_code == 404

    def test_enabled_false_404(self, client, harness, monkeypatch) -> None:
        self._seed(harness)
        _disable_jav(harness, monkeypatch)
        response = client.get(f"/t/p/original/jav/{JAV_TMDB_ID}/poster.jpg")
        assert response.status_code == 404


class TestSearchPayloadContract:
    """搜索响应字段契约（spec §3.3）。"""

    def test_required_fields(self, client, harness) -> None:
        harness.meta.results = SSIS_HITS
        result = client.get("/3/search/movie", params={"query": "SSIS-001"}).json()["results"][0]

        for field in (
            "adult", "backdrop_path", "id", "title", "original_title", "overview",
            "poster_path", "media_type", "original_language", "genre_ids",
            "popularity", "release_date", "vote_average", "vote_count", "video",
        ):
            assert field in result
        assert result["release_date"] == "2021-02-18"
        assert result["vote_average"] == 4.2
        assert result["genre_ids"] == [18]
