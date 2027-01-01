"""Pydantic data models for Markdown vocabulary candidates and Anki cards."""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .furigana import japanese_tokens
from .languages import Language


ShortText = Annotated[str, Field(max_length=240)]
LongText = Annotated[str, Field(max_length=8000)]


def japanese_focus_ranges(example: str, focus: str) -> list[tuple[int, int]]:
    """Match a literal mark first, then a learner's ordered, separated marks."""
    if not focus:
        return []
    parts = [focus] if focus in example else focus.split(" … ")
    ranges = []
    end = 0
    for part in parts:
        start = example.find(part, end)
        if start < 0 or not part:
            return []
        end = start + len(part)
        ranges.append((start, end))
    return ranges


class Candidate(BaseModel):
    """A bold vocabulary item extracted from Markdown with surrounding context."""

    id: int = Field(ge=1)
    term: ShortText
    example: LongText
    context: LongText
    line: int = Field(ge=1)
    language: Language = "en"


class WorkspaceCard(BaseModel):
    """Keep draft text as typed, including spaces at the cursor."""

    entry: ShortText = ""
    ipa: ShortText = ""
    part_of_speech: ShortText = ""
    meaning: LongText = ""
    example: LongText = ""
    focus: ShortText = ""
    translation: LongText = ""
    language: Language = "en"
    pitch: ShortText = ""
    entry_reading: LongText = ""
    example_reading: LongText = ""
    inflection: LongText = ""
    loanword_origin: ShortText = ""


class Card(WorkspaceCard):
    """Trim fields for preview, pronunciation and export."""

    model_config = ConfigDict(str_strip_whitespace=True)


class GeneratedFields(BaseModel):
    """Validated AI-generated fields for a single candidate."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    id: int
    entry: Annotated[ShortText, Field(min_length=1)]
    ipa: Annotated[ShortText, Field(min_length=1)]
    part_of_speech: Annotated[ShortText, Field(min_length=1)]
    meaning: Annotated[LongText, Field(min_length=1)]
    translation: Annotated[LongText, Field(min_length=1)]
    focus: ShortText = ""
    inflection: LongText = ""


class GeneratedBatch(BaseModel):
    """Structured JSON payload returned by the DeepSeek card generator."""

    cards: list[GeneratedFields]


class JapaneseGeneratedFields(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    id: int
    entry: Annotated[ShortText, Field(min_length=1)]
    pitch: Annotated[ShortText, Field(min_length=1)]
    part_of_speech: Annotated[ShortText, Field(min_length=1)]
    meaning: Annotated[LongText, Field(min_length=1)]
    entry_reading: LongText
    example_reading: LongText
    focus: ShortText = ""
    inflection: LongText = ""
    loanword_origin: ShortText = ""
    translation: Annotated[LongText, Field(min_length=1)]

    @model_validator(mode="after")
    def normalize_headword(self) -> "JapaneseGeneratedFields":
        """Only strip a copula attached to an adjectival stem, never a lexical kana."""
        # UniDic also parses the lexical adverbs どんなに etc. as stem + だ.
        if self.entry in {"こんなに", "そんなに", "あんなに", "どんなに"}:
            return self
        if not self.entry.endswith(("な", "だ", "に", "で", "なら")):
            return self
        tokens = japanese_tokens(self.entry)
        if len(tokens) < 2:
            return self
        stem, ending = tokens[-2:]
        adjective = (
            (stem.feature.pos1 == "形状詞" and stem.feature.pos2 != "助動詞語幹")
            or stem.feature.pos3 == "形状詞可能"
            or stem.feature.pos2 == "形状詞的"
        )
        if adjective and ending.feature.pos1 == "助動詞" and ending.feature.lemma == "だ":
            self.entry = self.entry.removesuffix(ending.surface)
            self.entry_reading = self.entry_reading.removesuffix(ending.surface)
        return self


class JapaneseGeneratedBatch(BaseModel):
    cards: list[JapaneseGeneratedFields]
