"""MetaTube 元数据 → TMDB `/3` 响应结构映射。

`title` 必须以番号开头（spec §3.3）：SA 的命名模板是 `{title}...{tmdb-{{ tmdbid }}}`，
id 里看不到番号，番号只能靠 title 落在文件名里。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

# 固定流派：metatube 返回的是日文字符串流派，无法映射到 TMDB genre_id
GENRE_ID = 18
GENRE_NAME = "剧情"


def poster_path(tmdb_id: int) -> str:
    """本项目自建的图片路径（由 /t/p 路由流式转发）。"""
    return f"/jav/{tmdb_id}/poster.jpg"


def backdrop_path(tmdb_id: int) -> str:
    """横版图路径（metatube 的 thumb 端点是 16:9）。"""
    return f"/jav/{tmdb_id}/backdrop.jpg"


def _release_date(value: Any) -> str:
    return str(value or "")[:10]


def _vote_average(item: Dict[str, Any]) -> float:
    try:
        return round(float(item.get("score") or 0), 1)
    except (TypeError, ValueError):
        return 0.0


def _title_of(item: Dict[str, Any], number: str) -> str:
    """标题固定以番号开头，中文标题优先。"""
    original = str(item.get("title") or "").strip()
    localized = str(item.get("title_zh") or "").strip()
    body = localized or original
    return f"{number} {body}".strip() if body else number


def build_search_result(tmdb_id: int, number: str, item: Dict[str, Any]) -> Dict[str, Any]:
    """构造 `search/movie|multi` 的 results 元素。"""
    original = str(item.get("title") or "").strip()
    return {
        "adult": True,
        "backdrop_path": backdrop_path(tmdb_id),
        "id": tmdb_id,
        "title": _title_of(item, number),
        "original_title": original or number,
        "overview": str(item.get("summary") or ""),
        "poster_path": poster_path(tmdb_id),
        "media_type": "movie",
        "original_language": "ja",
        "genre_ids": [GENRE_ID],
        "popularity": 0.0,
        "release_date": _release_date(item.get("release_date")),
        "vote_average": _vote_average(item),
        "vote_count": 1,
        "video": False,
    }


def build_search_payload(results: List[Dict[str, Any]]) -> Dict[str, Any]:
    """构造完整 TMDB 搜索响应。"""
    return {
        "page": 1,
        "results": results,
        "total_pages": 1,
        "total_results": len(results),
    }


def _cast(actors: Optional[List[Any]]) -> List[Dict[str, Any]]:
    cast: List[Dict[str, Any]] = []
    for index, actor in enumerate(actors or []):
        name = str(actor or "").strip()
        if not name:
            continue
        cast.append(
            {
                "id": index + 1,
                "name": name,
                "character": "",
                "order": index,
                "profile_path": None,
            }
        )
    return cast


def build_movie_detail(tmdb_id: int, number: str, item: Dict[str, Any]) -> Dict[str, Any]:
    """构造 `movie/{id}` 的完整电影对象（SA 会读的字段必须齐全）。"""
    original = str(item.get("title") or "").strip()
    runtime = item.get("runtime")
    try:
        runtime_value = int(runtime) if runtime is not None else 0
    except (TypeError, ValueError):
        runtime_value = 0

    return {
        "adult": True,
        "backdrop_path": backdrop_path(tmdb_id),
        "belongs_to_collection": None,
        "budget": 0,
        "genres": [{"id": GENRE_ID, "name": GENRE_NAME}],
        "homepage": str(item.get("homepage") or ""),
        "id": tmdb_id,
        "imdb_id": None,
        "original_language": "ja",
        "original_title": original or number,
        "overview": str(item.get("summary") or ""),
        "popularity": 0.0,
        "poster_path": poster_path(tmdb_id),
        "production_companies": [],
        "production_countries": [],
        "release_date": _release_date(item.get("release_date")),
        "revenue": 0,
        "runtime": runtime_value,
        "spoken_languages": [],
        "status": "Released",
        "tagline": "",
        "title": _title_of(item, number),
        "video": False,
        "vote_average": _vote_average(item),
        "vote_count": 1,
        "credits": {"cast": _cast(item.get("actors")), "crew": []},
        "images": {
            "posters": [
                {
                    "file_path": poster_path(tmdb_id),
                    "width": 800,
                    "height": 1200,
                    "aspect_ratio": 0.667,
                    "vote_average": 0,
                    "vote_count": 0,
                }
            ],
            "backdrops": [],
        },
        "external_ids": {"imdb_id": None},
        # SA 在 search 路径下用别名/翻译做番号比对，取不到就判「未匹配到 TMDB 媒体信息」。
        # 结构必须与 TMDB 官方 append 响应一致（键名 + 嵌套层级都不能变）。
        "alternative_titles": {
            "id": tmdb_id,
            "titles": [
                {"iso_3166_1": "JP", "title": original or number, "type": ""},
                {"iso_3166_1": "US", "title": number, "type": ""},
            ],
        },
        "translations": {
            "id": tmdb_id,
            "translations": [
                {
                    "iso_3166_1": "JP",
                    "iso_639_1": "ja",
                    "name": "日本語",
                    "english_name": "Japanese",
                    "data": {
                        "homepage": "",
                        "overview": str(item.get("summary") or ""),
                        "runtime": runtime_value,
                        "tagline": "",
                        "title": original or number,
                    },
                }
            ],
        },
    }


__all__ = [
    "GENRE_ID",
    "GENRE_NAME",
    "backdrop_path",
    "build_movie_detail",
    "build_search_payload",
    "build_search_result",
    "poster_path",
]
