"""JAV 番号判定与归一化（纯函数）测试。"""
from __future__ import annotations

import pytest

from modules.scrapers.jav.number import (
    candidate_numbers,
    is_number_like,
    match_item,
    normalize,
)


# spec §3.1 / §12.3：实测会被 metatube 假命中的正常影视名（v3 判据下 21/26 假命中）
FALSE_POSITIVES = [
    "1917", "1984", "2001", "2046", "2025", "2012", "300", "1994", "2026",
    "9-1-1", "009-1", "007", "10", "1780s", "1870s", "1880s", "1910s", "1940s", "2000s",
    "Q2079903", "Q26858756", "Q2923718", "Q79422769",
]
# spec §12.3：真番号形态必须仍然通过判定
TRUE_NUMBERS = [
    "SSIS-001", "ABP-477", "AARM-335", "FFT-036", "START-548",
    "259LUXU-1872", "200GANA-3318", "26ID-036", "ZUKO-070",
    "1START-548", "1FFT-036", "10musume_032026_01", "FC2-4802496",
]


class TestIsNumberLike:
    """番号形态判定（v4：纯数字一律不是番号）。"""

    @pytest.mark.parametrize("value", TRUE_NUMBERS)
    def test_accepts_number_shaped(self, value: str) -> None:
        assert is_number_like(value) is True

    @pytest.mark.parametrize("value", FALSE_POSITIVES)
    def test_rejects_false_positives(self, value: str) -> None:
        """纯数字 / 年代 / QID 必须判定为非番号，且不产生任何候选查询。"""
        assert is_number_like(value) is False
        assert candidate_numbers(value) == []

    def test_pure_number_is_never_fc2(self) -> None:
        """用户输入的纯数字（`4802496`）不得当 FC2 处理，必须走 TMDB。"""
        assert is_number_like("4802496") is False
        assert candidate_numbers("4802496") == []

    @pytest.mark.parametrize(
        "value",
        ["复仇者联盟", "Avengers Doomsday", "", "AB", "A!", "a b-c", "x" * 60],
    )
    def test_rejects_non_number_shaped(self, value: str) -> None:
        assert is_number_like(value) is False

    def test_letters_but_fuzzy_hit_kept_as_number(self) -> None:
        """`Adam-12` 有字母 → 形态上算番号，靠 `match_item` 严格自证拦住。"""
        assert is_number_like("Adam-12") is True
        items = [{"number": "IMBE-012", "provider": "JavBus", "score": 1}]
        numbers = [c.number for c in candidate_numbers("Adam-12")]
        assert match_item(items, numbers) is None


class TestNormalize:
    """归一化：大写、`_`→`-`、去空白、折叠连字符。"""

    def test_uppercases(self) -> None:
        assert normalize("ssis-001") == "SSIS-001"

    def test_underscore_to_dash(self) -> None:
        assert normalize("10musume_032026_01") == "10MUSUME-032026-01"

    def test_strips_whitespace_and_double_dash(self) -> None:
        assert normalize("  abp--477 ") == "ABP-477"

    def test_trims_leading_trailing_dash(self) -> None:
        assert normalize("-ssis-001-") == "SSIS-001"


class TestCandidateNumbers:
    """降级查询顺序：先原样、后清洗。"""

    def test_non_number_returns_empty(self) -> None:
        assert candidate_numbers("复仇者联盟") == []

    def test_plain_number_single_candidate(self) -> None:
        candidates = candidate_numbers("SSIS-001")
        assert len(candidates) == 1
        assert candidates[0].query == "SSIS-001"
        assert candidates[0].number == "SSIS-001"

    def test_leading_noise_kept_first(self) -> None:
        """`1FFT-036` 必须先原样查，再清洗。"""
        candidates = candidate_numbers("1FFT-036")
        assert [c.query for c in candidates] == ["1FFT-036", "FFT-036"]

    def test_start_number_raw_hit_candidate_first(self) -> None:
        """`1START-548` 原样可命中，清洗形式只能排第二。"""
        candidates = candidate_numbers("1START-548")
        assert candidates[0].query == "1START-548"
        assert candidates[1].number == "START-548"

    def test_fc2_two_queries_same_canonical(self) -> None:
        candidates = candidate_numbers("FC2-4802496")
        assert [c.query for c in candidates] == ["FC2-4802496", "4802496"]
        assert {c.number for c in candidates} == {"FC2-4802496"}

    def test_fc2_ppv_normalized(self) -> None:
        candidates = candidate_numbers("FC2-PPV-4802496")
        assert {c.number for c in candidates} == {"FC2-4802496"}
        assert candidates[-1].query == "4802496"

    @pytest.mark.parametrize(
        ("raw", "cleaned"),
        [
            ("SSIS-001-4K", "SSIS-001"),
            ("SSIS-001-C", "SSIS-001"),
            ("SSIS-001-UC", "SSIS-001"),
            ("SSIS-001-cd2", "SSIS-001"),
            ("SSIS-001-h264", "SSIS-001"),
        ],
    )
    def test_trailing_noise_stripped(self, raw: str, cleaned: str) -> None:
        candidates = candidate_numbers(raw)
        assert candidates[0].query == raw
        assert cleaned in {c.number for c in candidates}

    def test_hyphenated_name_without_noise(self) -> None:
        candidates = candidate_numbers("259LUXU-1872")
        assert [c.number for c in candidates] == ["259LUXU-1872"]

    @pytest.mark.parametrize("raw", ["1JJDA-071", "1ROE-460"])
    def test_single_leading_digit_stripped(self, raw: str) -> None:
        candidates = candidate_numbers(raw)
        assert [c.query for c in candidates] == [raw, raw[1:]]

    def test_tenmusume_kept_as_is(self) -> None:
        """`10musume_032026_01` 归一化后不再有可剥离噪声，候选只有一个。"""
        candidates = candidate_numbers("10musume_032026_01")
        assert [c.number for c in candidates] == ["10MUSUME-032026-01"]


class TestMatchItem:
    """严格匹配：模糊结果不能当成命中。"""

    def test_exact_match_only(self) -> None:
        items = [
            {"number": "C-2012", "provider": "JavBus", "score": 9},
            {"number": "n2012", "provider": "JavBus", "score": 9},
        ]
        assert match_item(items, ["2012"]) is None

    def test_exact_match_selected(self) -> None:
        items = [
            {"number": "C-2012", "provider": "JavBus", "score": 9},
            {"number": "2012", "provider": "MGS", "score": 0},
        ]
        assert match_item(items, ["2012"])["provider"] == "MGS"

    def test_prefers_higher_score(self) -> None:
        items = [
            {"number": "SSIS-001", "provider": "JavBus", "score": 0},
            {"number": "ssis-001", "provider": "FANZA", "score": 4.22},
        ]
        assert match_item(items, ["SSIS-001"])["provider"] == "FANZA"

    def test_fc2_suffix_match(self) -> None:
        items = [{"number": "MYWIFE-4802496", "provider": "MYWIFE", "score": 1}]
        assert match_item(items, ["FC2-4802496"]) is not None

    def test_fc2_suffix_needs_five_digits(self) -> None:
        """4 位数字不能走 FC2 尾号规则，否则会把年份当番号。"""
        items = [{"number": "MYWIFE-2012", "provider": "MYWIFE", "score": 1}]
        assert match_item(items, ["FC2-2012"]) is None

    def test_missing_number_field_skipped(self) -> None:
        items = [{"provider": "JavBus", "score": 3}, "garbage"]
        assert match_item(items, ["SSIS-001"]) is None

    def test_empty_items(self) -> None:
        assert match_item([], ["SSIS-001"]) is None

    def test_matches_any_candidate_number(self) -> None:
        """`1START-548` 清洗后的 `START-548` 也要能命中。"""
        items = [{"number": "START-548", "provider": "FANZA", "score": 1}]
        numbers = [c.number for c in candidate_numbers("1START-548")]
        assert match_item(items, numbers) is not None
