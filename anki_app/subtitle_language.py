"""Conservative target-language checks for automatic video recognition."""

import re
import unicodedata

from .furigana import _get_tagger
from .languages import Language
from .markdown_source import JAPANESE_CHAR


KANA = re.compile(r"[ぁ-ゖァ-ヺｦ-ﾟ]")
_HAN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_ENGLISH = re.compile(r"[A-Za-z]+(?:['’][A-Za-z]+)*")
_JAPANESE_CLAUSE = re.compile(r"[^。！？!?…\n、，；]+[。！？!?…、，；]*")
_ENGLISH_CLAUSE = re.compile(r"[^。！？!?\n]+[。！？!?]*")


def _japanese_clause(text: str) -> bool:
    normalized = unicodedata.normalize("NFKC", text)
    japanese = JAPANESE_CHAR.findall(normalized)
    if not japanese:
        return False

    kana_count = len(KANA.findall(normalized))
    if kana_count and kana_count * 5 >= len(japanese):
        return True

    # Japanese captions sometimes consist entirely of kanji (e.g. 了解, 大丈夫).
    # Require actual Japanese dictionary words, not merely CJK code points.
    words = [token for token in _get_tagger()(normalized) if _HAN.search(token.surface)]
    if not words or any(token.is_unk or token.feature.pos1 == "記号" for token in words):
        return False
    # UniDic splits compounds such as 富士山 and 東京駅 after the place name.
    if (
        len(words) == 2 and len(words[0].surface) >= 2
        and words[0].feature.pos3 == "地名" and words[1].feature.pos2 == "普通名詞"
        and words[0].surface + words[1].surface in normalized
    ):
        return True
    return len(words) == 1 or all(len(token.surface) >= 2 for token in words)


def filter_subtitle_text(text: str, language: Language) -> tuple[str, bool]:
    """Keep target-language clauses and report whether recognizable input was rejected."""
    pattern = _JAPANESE_CLAUSE if language == "ja" else _ENGLISH_CLAUSE
    accepted = []
    rejected = False
    for match in pattern.finditer(text):
        clause = match.group().strip()
        if not clause:
            continue
        if language == "ja":
            valid = _japanese_clause(clause)
        else:
            letters = sum(len(word) for word in _ENGLISH.findall(clause))
            valid = letters > 0 and letters >= len(JAPANESE_CHAR.findall(clause)) * 2
        if valid:
            accepted.append(clause)
        elif any(char.isalnum() for char in clause):
            rejected = True
    if accepted and not rejected:
        return text.strip(), False
    return ("".join(accepted) if language == "ja" else " ".join(accepted)), rejected
