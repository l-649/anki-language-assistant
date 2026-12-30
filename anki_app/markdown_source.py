"""Markdown parsing and bold English vocabulary candidate extraction."""

import re
from bisect import bisect_right
from collections.abc import Iterator
from unicodedata import name

from markdown_it import MarkdownIt
from markdown_it.rules_inline.state_inline import Delimiter, StateInline

from .cards import Candidate
from .languages import Language, MATERIAL_LABELS


def _adjacent_marks(state: StateInline, silent: bool) -> bool:
    """Read the four stars written by the editor as a close and an open."""
    start = state.pos
    end = start + 4
    if (
        start == 0
        or end >= state.posMax
        or not state.src.startswith("****", start)
        or state.src[start - 1].isspace()
        or state.src[end].isspace()
        or state.src[start - 1] == "*"
        or state.src[end] == "*"
    ):
        return False
    if not silent:
        for opening in (False, True):
            if opening:
                # Separate the two delimiter runs without adding text to the example.
                state.push("text", "", 0)
            for _ in range(2):
                state.push("text", "", 0).content = "*"
                state.delimiters.append(Delimiter(
                    marker=ord("*"), length=2, token=len(state.tokens) - 1,
                    end=-1, open=opening, close=not opening,
                ))
    state.pos = end
    return True


MARKDOWN = MarkdownIt("commonmark", {"html": False}).enable("table")
MARKDOWN.inline.ruler.before("emphasis", "adjacent_marks", _adjacent_marks)
MAX_CANDIDATES = 300
MAX_TERM_LENGTH = 240
SENTENCE_END = re.compile(r"""[.!?]+["'”’)\]]*(?=\s|[A-Z]|$)""")
ABBREVIATION = re.compile(r"\b(?:Mr|Mrs|Ms|Dr|Prof|Sr|Jr|St|vs|[A-Z])\.$")
JAPANESE_SENTENCE_END = re.compile(r"[。！？!?]+[」』）】\"'”’)]*")
JAPANESE_CHAR = re.compile(r"[\u3041-\u309f\u30a1-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff66-\uff9f\U00020000-\U0002fa1f\U00030000-\U000323af々〆〇]")
_FENCE_RE = re.compile(r"^\s*```(?:markdown|md|text)?\s*\n(.*?)\n\s*```\s*$", re.DOTALL | re.IGNORECASE)
_BLANK_LINES_RE = re.compile(r"\n{3,}")


def clean_extracted_markdown(raw: str) -> str:
    """Strip accidental code fences and normalize newlines in model output."""
    text = (raw or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if match := _FENCE_RE.match(text):
        text = match.group(1).strip()
    lines = [line.rstrip() for line in text.splitlines()]
    return _BLANK_LINES_RE.sub("\n\n", "\n".join(lines)).strip()


def plain_text(text: str) -> str:
    """Collapse consecutive whitespace into single spaces."""
    return " ".join(text.split())


def is_english_phrase(term: str) -> bool:
    """Return True when term contains ASCII letters and only Latin-script alphabetic chars."""
    return (
        bool(term)
        and len(term) <= MAX_TERM_LENGTH
        and bool(re.search(r"[A-Za-z]", term))
        and all(not char.isalpha() or "LATIN" in name(char, "") for char in term)
    )


def sentence_boundaries(text: str, language: Language = "en") -> list[int]:
    """Compute character offsets of sentence boundaries within a paragraph."""
    ends = [0]
    pattern = JAPANESE_SENTENCE_END if language == "ja" else SENTENCE_END
    for match in pattern.finditer(text):
        end = match.end()
        if not ABBREVIATION.search(text[max(0, end - 12):end]):
            ends.append(end)
    if ends[-1] < len(text):
        ends.append(len(text))
    return ends


CLAUSE_BREAK = re.compile(r"[、，；;\n]+|[,：:](?!\d)")


def card_example(text: str, start: int, end: int, language: Language) -> str:
    """Keep a short sentence or a contiguous group of clauses around the exact mark."""
    limit = 48 if language == "ja" else 160
    if len(text) <= limit:
        return plain_text(text)
    # Include the whole mark even when the learner selected across a comma.
    left = [0]
    right = []
    for match in CLAUSE_BREAK.finditer(text):
        if match.end() <= start:
            left.append(match.end())
        elif match.start() >= end:
            right.append(match.start())
    right.append(len(text))
    lo, hi = left.pop(), right[0]
    # Short interjections or list items need a neighbouring clause for context.
    minimum = 12 if language == "ja" else 36
    while hi - lo < minimum:
        choices = []
        if left:
            choices.append((left[-1], hi))
        if len(right) > 1:
            choices.append((lo, right[1]))
        if not choices:
            break
        a, b = min(choices, key=lambda pair: pair[1] - pair[0])
        if b - a > limit:
            break
        if a < lo:
            left.pop()
        else:
            right.pop(0)
        lo, hi = a, b
    return plain_text(text[lo:hi])


def extract_candidates(
    source: str, language: Language = "en", *, limit: int | None = MAX_CANDIDATES,
) -> list[Candidate]:
    """Extract unique (term, example) bold phrases from CommonMark text."""
    return list(iter_candidates(source, language, limit=limit))


def iter_candidates(
    source: str, language: Language, *, limit: int | None = MAX_CANDIDATES,
) -> Iterator[Candidate]:
    seen: set[tuple[str, str]] = set()
    block_line = 1

    for token in MARKDOWN.parse(source):
        if token.map is not None:
            block_line = token.map[0] + 1
        if not token.children:
            continue

        chunks: list[str] = []
        spans: list[tuple[int, int, int]] = []
        position = depth = start = 0
        line = start_line = block_line
        for child in token.children:
            if child.type == "strong_open":
                if depth == 0:
                    start, start_line = position, line
                depth += 1
            elif child.type == "strong_close":
                depth -= 1
                if depth == 0:
                    spans.append((start, position, start_line))
            elif child.type in {"text", "code_inline", "softbreak", "hardbreak"}:
                chunk = "\n" if child.type in {"softbreak", "hardbreak"} else child.content
                chunks.append(chunk)
                position += len(chunk)
                line += chunk.count("\n")

        if not spans:
            continue
        paragraph = "".join(chunks)
        boundaries = sentence_boundaries(paragraph, language)
        for start, end, line in spans:
            term = plain_text(paragraph[start:end])
            valid = is_english_phrase(term) or (
                language == "ja" and len(term) <= MAX_TERM_LENGTH and bool(JAPANESE_CHAR.search(term))
            )
            if not valid:
                continue
            left = boundaries[bisect_right(boundaries, start) - 1]
            right = boundaries[bisect_right(boundaries, end - 1)]
            left, right = max(left, start - 3200), min(right, end + 3200)
            example = card_example(paragraph[left:right], start - left, end - left, language)
            key = (term.casefold(), example.casefold())
            if key in seen:
                continue
            if len(seen) == limit:
                raise ValueError(f"加粗{MATERIAL_LABELS[language]}条目超过 {limit} 个，请分成多个材料文件。")
            seen.add(key)
            context = plain_text(paragraph[max(0, start - 480):end + 480])
            yield Candidate(
                id=len(seen),
                term=term,
                example=example,
                context=context,
                line=line,
                language=language,
            )
