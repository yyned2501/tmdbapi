"""JAV 番号形态判定、归一化与降级查询候选（纯函数，零 IO）。

判定规则（spec §3.1 v4）：`^[A-Za-z0-9][A-Za-z0-9_-]{2,40}$` 且含 ≥2 位数字
且**含 ≥1 个字母**（纯数字一律不是番号），并排除维基 QID 与年代写法。
查询策略：**先原样查，失败再清洗重查**——`1START-548` 原样可命中，
先洗成 `START-548` 反而可能查不到，顺序是正确性而不是优化。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, List, Optional

_NUMBER_SHAPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{2,40}$")
_DIGIT_RE = re.compile(r"\d")
_LETTER_RE = re.compile(r"[A-Za-z]")
# 维基数据 QID（`Q2079903`）：形似番号，实际是站内实体编号
_QID_RE = re.compile(r"^Q\d+$", re.IGNORECASE)
# 年代写法（`1780s`~`2000s`）：无字母已被上面的规则挡掉，这条是防御
_DECADE_RE = re.compile(r"^\d{3,4}s$", re.IGNORECASE)

# 尾缀噪声：发布组/画质/字幕标记，实测常见于整理后的文件名
_TRAILING_NOISE_RE = re.compile(
    r"(?:-cd\d+|-c|-uc|-4k|-h264|-破解|-无码|-中文字幕)+$",
    re.IGNORECASE,
)
# 前导噪声：`1FFT-036` → `FFT-036`（仅首轮查询失败后才允许剥）
_LEADING_NOISE_RE = re.compile(r"^1(?=[A-Za-z]{2,})")
# FC2 形态：`FC2-4802496` / `FC2-PPV-4802496`，metatube 只认纯数字
_FC2_RE = re.compile(r"^FC2[-_]?(?:PPV[-_]?)?(\d{5,})$", re.IGNORECASE)


@dataclass(frozen=True)
class NumberCandidate:
    """一次降级查询：发给 metatube 的查询串 + 归一化番号。"""

    query: str
    number: str


def normalize(raw: str) -> str:
    """把番号归一化为大写、`_`→`-`、无空白的比较形式。"""
    text = (raw or "").strip().upper()
    text = text.replace("_", "-")
    text = re.sub(r"\s+", "", text)
    text = re.sub(r"-{2,}", "-", text)
    return text.strip("-")


def is_number_like(raw: str) -> bool:
    """判断字符串是否具备番号形态（纯本地，不联网）。

    v4 加严（spec §3.1 / §12.1）：JavBus 番号空间里有 `1917`、`2025` 这类
    纯数字条目，若允许纯数字判定，《1917》会被严格相等匹配成 JAV。
    因此纯数字、QID、年代写法一律不算番号。
    """
    text = (raw or "").strip()
    if not _NUMBER_SHAPE_RE.match(text):
        return False
    if len(_DIGIT_RE.findall(text)) < 2:
        return False
    if not _LETTER_RE.search(text):  # ③ 必须含字母：纯数字一律不是番号
        return False
    if _QID_RE.match(text):  # ④ 维基 QID
        return False
    if _DECADE_RE.match(text):  # ⑤ 年代写法（③已覆盖，保留作防御）
        return False
    return True


def candidate_numbers(raw: str) -> List[NumberCandidate]:
    """按「原样 → 清洗 → FC2 纯数字」的顺序给出查询候选。

    返回空列表表示不是番号形态，调用方应立即走官方 TMDB 分支。
    """
    text = (raw or "").strip()
    if not is_number_like(text):
        return []

    candidates: List[NumberCandidate] = []
    seen: set[tuple[str, str]] = set()

    def _add(query: str, number: str) -> None:
        if not query or not number:
            return
        key = (query, number)
        if key in seen:
            return
        seen.add(key)
        candidates.append(NumberCandidate(query=query, number=number))

    fc2 = _FC2_RE.match(text)
    if fc2:
        # FC2 系列统一归一化到 `FC2-<数字>`，保证同一作品只有一个 id
        digits = fc2.group(1)
        canonical = f"FC2-{digits}"
        _add(text, canonical)
        _add(digits, canonical)
        return candidates

    # ① 原样查
    _add(text, normalize(text))

    # ② 原样未命中才清洗重查
    cleaned = _TRAILING_NOISE_RE.sub("", text)
    cleaned = _LEADING_NOISE_RE.sub("", cleaned)
    if cleaned and cleaned != text:
        _add(cleaned, normalize(cleaned))

    return candidates


def fc2_digits(numbers: Iterable[str]) -> set[str]:
    """从候选番号集合中提取 FC2 纯数字部分。"""
    digits: set[str] = set()
    for number in numbers:
        match = _FC2_RE.match(number or "")
        if match:
            digits.add(match.group(1))
    return digits


def _loose(n: str) -> str:
    """去掉连字符/下划线后的比较形式。"""
    return re.sub(r"[-_]", "", n)


def negative_key_forms(numbers: Iterable[str]) -> set[str]:
    """命中后要清掉的负缓存番号形态：候选本身 + 去分隔符形式。

    同一个作品在 `SSIS002` / `SSIS-002` 两种写法下各有一条 `jav:neg`，
    只清当前写法会让另一种继续被挡回官方 TMDB，所以两种都清。
    """
    forms: set[str] = set()
    for number in numbers:
        if not number:
            continue
        forms.add(number)
        forms.add(_loose(number))
    return forms


def _score_of(item: dict) -> float:
    try:
        return float(item.get("score") or 0)
    except (TypeError, ValueError):
        return 0.0


def match_item(items: Iterable[dict], numbers: Iterable[str]) -> Optional[dict]:
    """从 metatube 搜索结果中挑出与候选番号严格匹配的一条。

    metatube 的搜索是模糊匹配（`2012` 会返回 `C-2012` 等无关结果），
    因此必须用 `number` 字段做严格比对，否则会把正常影视错归档成 JAV。
    唯一放宽处：候选本身不含分隔符时，按去连字符形式兜底比较
    （`SSIS002` ↔ metatube 返回的 `SSIS-002`），优先级低于严格命中。
    """
    wanted = {normalize(n) for n in numbers if n}
    if not wanted:
        return None
    # 只有候选本身不含分隔符时才启用宽松匹配；正常 `SSIS-002` 查询行为不变
    wanted_loose = {_loose(w) for w in wanted if "-" not in w}
    digits = fc2_digits(wanted)

    ranked: list[tuple[int, float, str, dict]] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        normalized = normalize(str(item.get("number") or ""))
        if not normalized:
            continue
        if normalized in wanted:
            rank = 0
        elif wanted_loose and _loose(normalized) in wanted_loose:
            rank = 1  # 宽松命中（`SSIS002` ↔ `SSIS-002`），排在同形之后
        elif any(normalized.endswith(f"-{d}") for d in digits):
            # FC2 命中时 provider 侧番号形如 `MYWIFE-4802496`
            rank = 2
        else:
            continue
        ranked.append((rank, -_score_of(item), str(item.get("provider") or ""), item))

    if not ranked:
        return None
    best = min(ranked, key=lambda entry: (entry[0], entry[1], entry[2]))
    return best[3]


__all__ = [
    "NumberCandidate",
    "candidate_numbers",
    "fc2_digits",
    "is_number_like",
    "match_item",
    "negative_key_forms",
    "normalize",
]
