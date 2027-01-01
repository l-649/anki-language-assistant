"""Offline Japanese furigana annotation using MeCab (fugashi + unidic-lite)."""

from __future__ import annotations

import re
import threading
from functools import lru_cache

from .japanese_readings import contextual_reading

KANJI_CHAR = r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0002fa1f\U00030000-\U000323af々〆〇ヶ]"
KANJI_RUN = re.compile(rf"{KANJI_CHAR}+")
KATAKANA_CHAR = re.compile(r"[\u30a1-\u30f6]")

_THREAD_LOCAL = threading.local()


def katakana_to_hiragana(text: str) -> str:
    """Convert standard katakana characters (ァ–ヶ) to hiragana (ぁ–ゖ)."""
    return KATAKANA_CHAR.sub(lambda match: chr(ord(match.group(0)) - 0x60), text)


def _get_tagger():
    tagger = getattr(_THREAD_LOCAL, "tagger", None)
    if tagger is None:
        import fugashi  # Lazy import so app startup remains fast when unused.

        tagger = fugashi.Tagger()
        _THREAD_LOCAL.tagger = tagger
    return tagger


def japanese_tokens(text: str):
    """Tokenize with the same per-thread UniDic dictionary used for readings."""
    try:
        return _get_tagger()(text)
    except (ImportError, RuntimeError):
        return []


def _align_token(surface: str, reading_hira: str) -> list[tuple[str, str]]:
    """Attach hiragana readings only to kanji runs, leaving okurigana unannotated."""
    if not surface or not reading_hira or not KANJI_RUN.search(surface):
        return [(surface, "")]

    pieces: list[tuple[bool, str]] = []
    cursor = 0
    for match in KANJI_RUN.finditer(surface):
        if match.start() > cursor:
            pieces.append((False, surface[cursor:match.start()]))
        pieces.append((True, match.group(0)))
        cursor = match.end()
    if cursor < len(surface):
        pieces.append((False, surface[cursor:]))

    if len(pieces) == 1 and pieces[0][0]:
        return [(surface, reading_hira)]

    pattern_parts = [
        "(.+?)" if is_kanji else re.escape(katakana_to_hiragana(chunk))
        for is_kanji, chunk in pieces
    ]
    match = re.fullmatch("".join(pattern_parts), reading_hira)
    if match:
        result: list[tuple[str, str]] = []
        group_index = 1
        for is_kanji, chunk in pieces:
            if is_kanji:
                result.append((chunk, match.group(group_index)))
                group_index += 1
            else:
                result.append((chunk, ""))
        return result

    # Fallback: trim matching hiragana prefix/suffix and annotate the inner span.
    surface_hira = katakana_to_hiragana(surface)
    prefix = 0
    while (
        prefix < len(surface)
        and prefix < len(reading_hira)
        and not KANJI_RUN.match(surface[prefix])
        and surface_hira[prefix] == reading_hira[prefix]
    ):
        prefix += 1
    suffix = 0
    while (
        suffix < len(surface) - prefix
        and suffix < len(reading_hira) - prefix
        and not KANJI_RUN.match(surface[len(surface) - 1 - suffix])
        and surface_hira[len(surface) - 1 - suffix] == reading_hira[len(reading_hira) - 1 - suffix]
    ):
        suffix += 1

    result = []
    if prefix:
        result.append((surface[:prefix], ""))
    mid_surface = surface[prefix : len(surface) - suffix if suffix else len(surface)]
    mid_reading = reading_hira[prefix : len(reading_hira) - suffix if suffix else len(reading_hira)]
    if mid_surface:
        result.append((mid_surface, mid_reading if KANJI_RUN.search(mid_surface) else ""))
    if suffix:
        result.append((surface[len(surface) - suffix :], ""))
    return result or [(surface, "")]


def _merge_plain_runs(runs: list[tuple[str, str]]) -> list[list[str]]:
    """Merge adjacent unannotated spans into compact [base, reading] pairs."""
    merged: list[list[str]] = []
    for base, reading in runs:
        if not base:
            continue
        if not reading and merged and not merged[-1][1]:
            merged[-1][0] += base
        else:
            merged.append([base, reading])
    return merged


# Keep numeric counter readings distinct from legacy 4月[がつ] (only 月 annotated).
_RUBY = re.compile(rf"(?:(?<!\d)(\d{{1,2}}))?({KANJI_CHAR}+)\[([ぁ-ゖァ-ヶー・]+)\]")


def ruby_parts(annotated: str) -> list[tuple[str, str]]:
    """Parse editable 漢字[かな] notation, including compound counters like 4月[しがつ]."""
    parts = []
    position = 0
    for match in _RUBY.finditer(annotated):
        start = match.start(2)
        if match[1]:
            counter = contextual_reading(match[1] + match[2], 0, match[1])
            reading = katakana_to_hiragana(match[3])
            first_day = int(match[1]) == 1 and match[2] == "日" and reading == "ついたち"
            if first_day or counter == (match[1] + match[2], reading):
                start = match.start()
        parts.append((annotated[position:start], ""))
        parts.append((annotated[start:match.end(2)], match[3]))
        position = match.end()
    parts.append((annotated[position:], ""))
    return parts


def _proposals(text: str, annotated: str) -> dict[tuple[int, int], str]:
    """Only accept hints whose bases exactly reproduce the source including punctuation."""
    hints = {}
    offset = 0
    for base, reading in ruby_parts(annotated):
        if not text.startswith(base, offset):
            return {}
        if reading:
            hints[offset, offset + len(base)] = katakana_to_hiragana(reading)
        offset += len(base)
    return hints if offset == len(text) else {}


@lru_cache(maxsize=1024)
def word_features(surface: str) -> tuple:
    """Return UniDic analyses that cover the exact word as a single token."""
    try:
        return tuple(
            analysis[0].feature for analysis in _get_tagger().nbestToNodeList(surface, 12)
            if len(analysis) == 1 and analysis[0].surface == surface and analysis[0].feature.kana
        )
    except (ImportError, RuntimeError):
        return ()


def _alternatives(surface: str) -> frozenset[str]:
    """Consult alternative dictionary analyses only for disputed words, never whole paragraphs."""
    return frozenset(katakana_to_hiragana(feature.kana) for feature in word_features(surface))


# UniDic indexes whole words. Some readings occur only in compounds or before
# okurigana and are absent from its standalone entries.
_BOUND_READINGS = {
    "付": ("つ",), "持": ("も",), "習": ("しゅう",), "験": ("けん",),
    "読": ("よ",), "書": ("か",), "引": ("ひ",), "取": ("と",),
    "図": ("と",), "切": ("きっ",),
}
_VOICED = str.maketrans("かきくけこさしすせそたちつてとはひふへほ", "がぎぐげござじずぜぞだぢづでどばびぶべぼ")
_P_SOUND = str.maketrans("はひふへほ", "ぱぴぷぺぽ")


@lru_cache(maxsize=2048)
def _character_readings(char: str) -> frozenset[str]:
    return _alternatives(char).union(_BOUND_READINGS.get(char, ()))


def _matching_ends(base: str, kana: str, index: int, start: int) -> set[int]:
    char = base[index]
    if char == "々" and index:
        char = base[index - 1]
    candidates = _character_readings(char)
    if base.startswith("日本", index):
        candidates = candidates.union(("に", "にっ"))
    ends = set()
    for reading in candidates:
        if not reading or reading == "*":
            continue
        variants = {reading}
        if index:
            variants.add(reading[0].translate(_VOICED) + reading[1:])
            if kana[start - 1] in "っん":
                variants.add(reading[0].translate(_P_SOUND) + reading[1:])
        end = start + len(reading)
        # A small っ closes the previous syllable (e.g. 発表 → はっ・ぴょう).
        if (len(reading) > 1 and reading[-1] in "くきちつ" and end < len(kana)
                and kana[end] in "かきくけこさしすせそたちつてとぱぴぷぺぽ"):
            variants.add(reading[:-1] + "っ")
        if end <= len(kana) and kana[start:end] in variants:
            ends.add(end)
    return ends


@lru_cache(maxsize=4096)
def _split_compound(base: str, reading: str) -> tuple[tuple[str, str], ...]:
    """Only split when one complete alignment explains the existing reading."""
    whole = ((base, reading),)
    kana = katakana_to_hiragana(reading)
    # Offset -> unique boundaries so far, or None if several paths converge.
    paths = {0: ()}
    for index in range(len(base)):
        following = {}
        for start, boundaries in paths.items():
            for end in _matching_ends(base, kana, index, start):
                if end < len(kana) and kana[end] in "ぁぃぅぇぉゃゅょゎっー":
                    continue
                if len(kana) - end < len(base) - index - 1:
                    continue
                following[end] = None if end in following or boundaries is None else boundaries + (end,)
        if not following:
            return whole
        paths = following
    boundaries = paths.get(len(kana))
    if not boundaries:
        return whole
    return tuple((char, reading[left:right]) for char, left, right in zip(base, (0,) + boundaries, boundaries))


def display_runs(runs: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Lay out ruby without changing the editable annotation or spoken text."""
    result = []
    for base, reading in runs:
        if 2 <= len(base) <= 12 and len(base) <= len(reading) <= 48 and KANJI_RUN.fullmatch(base):
            result.extend(_split_compound(base, reading))
        else:
            result.append((base, reading))
    return result


def _reading_runs(text: str, hints: dict[tuple[int, int], str]) -> list[tuple[str, str]]:
    tokens = []
    cursor = 0
    for token in japanese_tokens(text):
        start = text.find(token.surface, cursor)
        if start >= 0 and token.surface:
            cursor = start + len(token.surface)
            tokens.append((start, cursor, token))
    ends = {end for _, end, _ in tokens}
    compounds = {start: (text[start:end], reading) for (start, end), reading in hints.items() if end in ends}
    runs = []
    cursor = 0
    for index, (start, end, token) in enumerate(tokens):
        if start < cursor:
            continue
        if start > cursor:
            runs.append((text[cursor:start], ""))
        surface = token.surface
        cursor = end
        override = contextual_reading(text, start, surface)
        if surface == "人" and index:
            previous = tokens[index - 1][2]
            if previous.feature.pos3 == "地名" or previous.surface in ("外国", "社会", "現代", "宇宙"):
                override = ("人", "じん")
        # A verbal noun + を + 行った describes performing an action.
        if surface == "行っ" and index >= 2 and tokens[index - 1][2].surface == "を":
            if tokens[index - 2][2].feature.pos3 == "サ変可能":
                override = ("行", "おこな")
        if override:
            base, reading = override
            if start + len(base) in ends:
                # An isolated headword lacks sentence context, e.g. 一日 can
                # mean the first of a month or a full day.
                hint = hints.get((start, start + len(base)))
                if base == text and hint and hint != reading and hint in _alternatives(base):
                    reading = hint
                runs.append((base, reading))
                cursor = start + len(base)
                continue
            if surface.startswith(base) and not KANJI_RUN.search(surface[len(base):]):
                runs.extend([override, (surface[len(base):], "")])
                continue
        if not KANJI_RUN.search(surface):
            runs.append((surface, ""))
            continue
        # Preserve a contextual compound reading when UniDic splits it into
        # multiple words (e.g. place names). Never cut through an inflection.
        if start in compounds:
            base, reading = compounds[start]
            if len(base) > len(surface) and KANJI_RUN.fullmatch(base):
                runs.append((base, reading))
                cursor = start + len(base)
                continue
        kana = getattr(token.feature, "kana", None)
        reading = katakana_to_hiragana(kana) if kana and kana != "*" else ""
        if surface == "私" and token.feature.pos1 == "代名詞":
            reading = "わたし"
        # Compare the entire inflected form. 食[たべ]べる would give たべべ, not たべ.
        if hints:
            proposed = KANJI_RUN.sub(
                lambda m: hints.get((start + m.start(), start + m.end()), m[0]), surface,
            )
            proposed = katakana_to_hiragana(proposed)
            if proposed != reading and not KANJI_RUN.search(proposed):
                if not reading or token.feature.pos2 == "固有名詞" or proposed in _alternatives(surface):
                    reading = proposed
        runs.extend(_align_token(surface, reading))
    if cursor < len(text):
        runs.append((text[cursor:], ""))
    return runs


def annotate_text(text: str) -> list[list[str]]:
    """Return compact [base, reading] pairs whose bases concatenate exactly to text."""
    if not text or not KANJI_RUN.search(text):
        return [[text, ""]] if text else []
    return _merge_plain_runs(display_runs(_reading_runs(text, {})))


def checked_reading(text: str, annotated: str) -> str:
    """Check newly generated cards, leaving saved and manually edited readings alone."""
    if not KANJI_RUN.search(text):
        return text
    hints = _proposals(text, annotated)
    runs = _reading_runs(text, hints)
    result = "".join(f"{base}[{reading}]" if reading else base for base, reading in runs)
    if not any(reading for _, reading in runs) and hints:
        return annotated
    return result if len(result) <= 8000 else text


def annotate_blocks(blocks: list[str]) -> list[list[list[str]]]:
    """Annotate a list of plain-text Japanese blocks."""
    return [annotate_text(block) for block in blocks]
