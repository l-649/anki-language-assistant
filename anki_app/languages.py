"""Supported learning languages and common language-code matching."""

from typing import Literal


Language = Literal["en", "ja"]
LANGUAGE_LABELS: dict[Language, str] = {"en": "英语", "ja": "日语"}
MATERIAL_LABELS: dict[Language, str] = {"en": "英文", "ja": "日文"}
LANGUAGE_CODES = {"en": {"en", "eng"}, "ja": {"ja", "jpn", "jp"}}


def matches_language(code: str, language: Language) -> bool:
    return code.lower().replace("_", "-").removeprefix("ai-").split("-")[0] in LANGUAGE_CODES[language]
