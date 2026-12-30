"""Contextual Japanese readings that span dictionary tokens, including counters."""

import re


_DIGITS = ("", "いち", "に", "さん", "よん", "ご", "ろく", "なな", "はち", "きゅう")
_KANJI = "〇一二三四五六七八九"
_DAYS = {
    2: "ふつか", 3: "みっか", 4: "よっか", 5: "いつか", 6: "むいか", 7: "なのか",
    8: "ようか", 9: "ここのか", 10: "とおか", 14: "じゅうよっか",
    20: "はつか", 24: "にじゅうよっか",
}
_REGULAR_UNITS = {"冊": "さつ", "歳": "さい", "個": "こ", "回": "かい", "階": "かい", "件": "けん", "軒": "けん"}
_COUNTER = re.compile(
    r"([0-9０-９]{1,2}|[一二三四五六七八九]?十[一二三四五六七八九]?|[一二三四五六七八九])"
    rf"(日中|[月日時分人本匹杯{''.join(_REGULAR_UNITS)}])"
)
_TIME_CONTEXT = re.compile(r"(?:間|後|前|ほど|くらい|ぐらい|以内|程度|かか|待|遅|早|経)")
# Prefer everyday readings in conversational material. Match only whole tokens.
_PHRASES = {
    "日本語": "にほんご", "日本人": "にほんじん", "日本": "にほん",
    "一昨日": "おととい", "明後日": "あさって", "何曜日": "なんようび",
    "生年月日": "せいねんがっぴ",
    "今日中": "きょうじゅう", "明日中": "あしたじゅう", "今週中": "こんしゅうじゅう",
    "月曜日": "げつようび", "火曜日": "かようび", "水曜日": "すいようび",
    "木曜日": "もくようび", "金曜日": "きんようび", "土曜日": "どようび", "日曜日": "にちようび",
}
_PHRASE = re.compile("|".join(sorted(_PHRASES, key=len, reverse=True)))


def _number(number: str) -> int:
    if number.isdecimal():
        return int(number)
    tens, ten, ones = number.partition("十")
    if not ten:
        return _KANJI.index(number)
    return (_KANJI.index(tens) if tens else 1) * 10 + _KANJI.index(ones)


def _counter_reading(number: int, unit: str, before: str, after: str) -> str:
    if not number:
        return ""
    tens, digit = divmod(number, 10)
    prefix = ((_DIGITS[tens] if tens > 1 else "") + "じゅう") if tens else ""
    normal = prefix + _DIGITS[digit]
    if unit == "月" and number <= 12:
        return {4: "し", 7: "しち", 9: "く"}.get(number, normal) + "がつ"
    if unit == "日中" and number == 1:
        return "いちにちじゅう"
    if unit == "日" and number <= 31:
        if number == 1:
            return "ついたち" if before.endswith("月") and not after.startswith("間") else "いちにち"
        return _DAYS.get(number, prefix + {7: "しち", 9: "く"}.get(digit, _DIGITS[digit]) + "にち")
    if unit == "時" and number <= 24:
        return prefix + {4: "よ", 7: "しち", 9: "く"}.get(digit, _DIGITS[digit]) + "じ"
    if unit == "人":
        return {1: "ひとり", 2: "ふたり"}.get(number, prefix + ("よ" if digit == 4 else _DIGITS[digit]) + "にん")
    if unit == "歳" and number == 20:
        return "はたち"
    if unit not in _REGULAR_UNITS and unit not in {"分", "本", "匹", "杯"}:
        return ""
    if digit == 0:
        normal = normal.removesuffix("う") + "っ"
    elif digit in (1, 8) or (digit == 6 and unit not in ("歳", "冊")):
        normal = prefix + {1: "いっ", 6: "ろっ", 8: "はっ"}[digit]
    if unit in _REGULAR_UNITS:
        if digit == 3 and unit in ("階", "軒"):
            return normal + ("がい" if unit == "階" else "げん")
        return normal + _REGULAR_UNITS[unit]
    if unit == "分":
        return normal + ("ぷん" if digit in (0, 1, 3, 4, 6, 8) else "ふん")
    ending = {"本": ("ほん", "ぼん", "ぽん"), "匹": ("ひき", "びき", "ぴき"), "杯": ("はい", "ばい", "ぱい")}[unit]
    return normal + ending[2 if normal.endswith("っ") else 1 if digit == 3 else 0]


def contextual_reading(text: str, start: int, surface: str) -> tuple[str, str] | None:
    """Return a proposed span. The caller verifies the end is a token boundary."""
    phrase = _PHRASE.match(text, start)
    if phrase:
        return phrase[0], _PHRASES[phrase[0]]
    before = text[max(0, start - 6):start]
    counter = _COUNTER.match(text, start)
    if counter and not re.search(r"[\d〇一二三四五六七八九十百千万億]$", before):
        after = text[counter.end():counter.end() + 6]
        if counter[0] == "十分" and not (before.endswith(("時", "あと", "残り")) or _TIME_CONTEXT.match(after)):
            return None  # 十分な and 十分に are not durations.
        reading = _counter_reading(_number(counter[1]), counter[2], before, after)
        if reading and counter[2] in ("日", "分", "時") and after.startswith("間"):
            return counter[0] + "間", reading + "かん"
        if reading:
            return counter[0], reading
    after = text[start + len(surface):start + len(surface) + 6]
    if surface == "日" and before.endswith(("誕生", "記念", "発売", "予定", "締切", "給料", "開始", "出発", "到着")):
        return surface, "び"
    if text.startswith("何時", start) and (before.endswith("今") or text.startswith(("です", "から", "まで", "半", "ごろ", "頃"), start + 2)):
        return "何時", "なんじ"
    if text.startswith("何分", start) and _TIME_CONTEXT.match(text, start + 2):
        return "何分", "なんぷん"
    if surface == "何" and after.startswith(("を", "が", "に", "も", "か", "は", "より")):
        return surface, "なに"
    if surface in ("行っ", "行く", "行き", "行か") and before.endswith(("へ", "に")):
        return "行", "い"
    if surface in ("開い", "開く", "開き", "開か") and before.endswith(("ドアが", "戸が", "窓が", "扉が")):
        return "開", "あ"
    return None
