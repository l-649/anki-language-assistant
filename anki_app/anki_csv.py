"""Anki HTML CSV template validation, rendering, and deduplicated export."""

import csv
import io
import re
from html import escape
from string import Template

from .cards import Card
from .furigana import display_runs, japanese_tokens, ruby_parts
from .japanese_pitch import display_accent
from .languages import Language, LANGUAGE_LABELS


# Strictly matches the two-column HTML layout in others/anki模板.csv.
FRONT = Template(
    '<div style="text-align:center; line-height:1.5;">'
    '<div style="font-size:26px; font-weight:700;">$entry</div>'
    '<div style="font-size:17px; margin-top:4px;">$ipa</div></div>'
)
BACK = Template(
    '<div style="text-align:left; line-height:1.65;">'
    '$entry_audio'
    '<div style="margin-bottom:4px;"><b>词性：</b>$part_of_speech</div>'
    '<div style="margin-bottom:10px;"><b>释义：</b>$meaning</div>'
    '$inflection'
    '<hr style="border:0; border-top:1px solid #d6d6d6; margin:10px 0;">'
    '<div style="margin-bottom:4px;"><b>例句</b></div>'
    '<div style="margin-bottom:8px;">$example</div>'
    '$example_audio'
    '<div style="color:#555;"><b>译文：</b>$translation</div></div>'
)

# Keep the colors in the fields so existing Anki note types can use them on import.
JAPANESE_CARD_STYLE = (
    '<style>'
    '.nightMode,.night_mode,[data-theme=dark]{'
    '--ja-paper:#242520;--ja-ink:#efefe5;--ja-muted:#c5c6bc}'
    ':is(.card,#qa,.anki-surface[lang=ja]){'
    'background-color:var(--ja-paper,#fbfbf7);color:var(--ja-ink,#292a24)}'
    ':is(.card,#qa,.anki-surface[lang=ja]) div[style*="color:#555"]{'
    'color:var(--ja-muted,#555)!important}'
    '</style>'
)

# The question shows the headword with a left-aligned [例] sentence below a divider.
JAPANESE_FRONT = Template(
    '<div style="text-align:center; line-height:1.5;">'
    '<div style="font-size:26px; font-weight:700;">$entry</div>'
    '<hr style="border:0; border-top:1px solid #d6d6d6; margin:12px 0;">'
    '<div style="text-align:left; font-size:15px; line-height:1.6; color:#555;">[例] $plain_example</div></div>'
)
_CENTERED_EXAMPLE_JAPANESE_FRONT = Template(
    '<div style="text-align:center; line-height:1.5;">'
    '<div style="font-size:26px; font-weight:700;">$entry</div>'
    '<div style="font-size:15px; line-height:1.6; color:#555; margin-top:10px;">$plain_example</div></div>'
)
_EXAMPLE_ONLY_JAPANESE_FRONT = Template(
    '<div style="text-align:center; line-height:1.65;">'
    '<div style="font-size:22px;">$plain_example</div></div>'
)
_HEADWORD_JAPANESE_FRONT = Template(
    '<div style="text-align:center; line-height:1.5;">'
    '<div style="font-size:26px; font-weight:700;">$entry</div></div>'
)
_HEADWORD_ROW = '<div style="font-size:24px; font-weight:700; margin-bottom:8px;">$headword$accent</div>'
_LEGACY_HEADWORD_ROW = '<div style="font-size:28px; font-weight:700; margin-bottom:8px;">$headword$accent</div>'
_ACCENT_STYLE = "font-size:0.68em; margin-left:0.4em;"
# Match the left inset to the replay column so the headword stays centered.
_PLAYBACK_WIDTH = "52px"
_PLAYBACK_COLUMN = (
    f'</span><span style="display:flex; justify-content:flex-end; flex:0 0 {_PLAYBACK_WIDTH}; '
    'font-size:18px; line-height:1;">'
)
_INLINE_SOUND_STYLE = "display:inline-block; margin-left:0.4em; vertical-align:middle;"
JAPANESE_BACK = Template(
    '<div style="text-align:center; line-height:1.5;">'
    '<div style="font-size:26px; font-weight:700;">$header_row</div>'
    '<hr style="border:0; border-top:1px solid #d6d6d6; margin:12px 0;">'
    '<div style="text-align:left; line-height:1.65;">'
    '$origin_row'
    '<div style="margin-bottom:4px;"><b>词性：</b>$part_of_speech</div>'
    '<div style="margin-bottom:4px;"><b>释义：</b>$meaning</div>'
    '<div style="margin-bottom:10px;">$inflection</div>'
    '<hr style="border:0; border-top:1px solid #d6d6d6; margin:10px 0;">'
    '<div style="margin-bottom:8px;">$example_row</div>'
    '<div style="color:#555;"><b>译文：</b>$translation</div></div></div>'
)
_INLINE_AUDIO_JAPANESE_BACK = Template(JAPANESE_BACK.template.replace(
    '$header_row', '$back_header$entry_playback',
).replace('$example_row', '<b>例句：</b>$example$example_playback'))
_BLOCK_AUDIO_JAPANESE_BACK = Template(JAPANESE_BACK.template.replace(
    '$header_row', '$back_header',
).replace('$origin_row', '$origin_row$entry_audio').replace(
    '$example_row</div>', '<b>例句：</b>$example</div>$example_audio',
))
_DUPLICATED_HEADER_JAPANESE_BACK = Template(
    '<div style="text-align:center; line-height:1.5;">'
    '<div style="font-size:26px; font-weight:700;">$entry</div>'
    '<hr style="border:0; border-top:1px solid #d6d6d6; margin:12px 0;">'
    '<div style="text-align:left; line-height:1.65;">'
    f'{_HEADWORD_ROW}'
    '$entry_audio'
    '<div style="margin-bottom:4px;"><b>词性：</b>$part_of_speech</div>'
    '<div style="margin-bottom:4px;"><b>释义：</b>$meaning</div>'
    '<div style="margin-bottom:10px;">$inflection</div>'
    '<hr style="border:0; border-top:1px solid #d6d6d6; margin:10px 0;">'
    '<div style="margin-bottom:8px;"><b>例句：</b>$example</div>'
    '$example_audio'
    '<div style="color:#555;"><b>译文：</b>$translation</div></div></div>'
)
_STACKED_EXAMPLE_JAPANESE_BACK = Template(_DUPLICATED_HEADER_JAPANESE_BACK.template.replace(
    '<div style="margin-bottom:8px;"><b>例句：</b>$example</div>',
    '<div style="margin-bottom:4px;"><b>例句</b></div><div style="margin-bottom:8px;">$example</div>',
))
_PREV_JAPANESE_BACK = Template(
    '<div style="text-align:left; line-height:1.65;">'
    f'{_LEGACY_HEADWORD_ROW}'
    '$entry_audio'
    '<div style="margin-bottom:4px;"><b>词性：</b>$part_of_speech</div>'
    '<div style="margin-bottom:4px;"><b>释义：</b>$meaning</div>'
    '$loanword_origin'
    '<div style="margin-bottom:10px;">$inflection</div>'
    '<hr style="border:0; border-top:1px solid #d6d6d6; margin:10px 0;">'
    '<div style="margin-bottom:4px;"><b>例句</b></div>'
    '<div style="margin-bottom:8px;">$example</div>'
    '$example_audio'
    '<div style="color:#555;"><b>译文：</b>$translation</div></div>'
)
_LEGACY_JAPANESE_FRONT = Template(_HEADWORD_JAPANESE_FRONT.template.replace(
    '$entry</div></div>',
    '$headword</div><div style="font-size:17px; margin-top:4px;">东京式音调：$pitch</div></div>',
))
_LEGACY_JAPANESE_BACK = Template(_PREV_JAPANESE_BACK.template.replace(
    _LEGACY_HEADWORD_ROW, "$reading",
).replace("<b>例句</b>", "<b>原文例句</b>"))
RUBY = r"<ruby>[^<>]+<rt>[^<>]+</rt></ruby>"
RUBY_TEXT = rf"(?:[^<>]|{RUBY})*"
_KATAKANA_RE = re.compile(r"[\u30A1-\u30FA\u30FD-\u30FF]")
_KANJI_RE = re.compile(r"[\u4E00-\u9FFF\u3400-\u4DBF\u3005]")
_ENGLISH_ORIGIN_PREFIX_RE = re.compile(r"^(?:(?:来自|源自)\s*)?(?:英语|英語)[：:\s]*")
_SOUND_REFERENCE_PATTERN = r"\[sound:[a-zA-Z0-9_.-]+\]"


def _playback_start(centered: bool) -> str:
    inset = f" padding-left:{_PLAYBACK_WIDTH};" if centered else ""
    return (
        f'<span style="display:flex; align-items:center;{inset}">'
        '<span style="flex:1; min-width:0; overflow-wrap:anywhere;">'
    )


def _playback_row(content: str, filename: str | None, *, centered: bool = False) -> str:
    if not filename:
        return content
    return f"{_playback_start(centered)}{content}{_PLAYBACK_COLUMN}[sound:{escape(filename)}]</span></span>"


def _playback_pattern(content: str, *, centered: bool = False) -> str:
    start = re.escape(_playback_start(centered))
    column = re.escape(_PLAYBACK_COLUMN)
    return rf"(?:{content}|{start}{content}{column}{_SOUND_REFERENCE_PATTERN}</span></span>)"


def template_pattern(template: Template, *, japanese: bool = False) -> re.Pattern[str]:
    """Compile a strict fullmatch pattern for a card HTML template."""
    parts = re.split(r"(\$\w+)", template.template)
    plain_example = r"[^<>]*(?:<b>[^<>]*</b>[^<>]*)*"
    fragments = {
        "$example": plain_example,
        "$inflection": r'(?:<div style="margin-bottom:10px;"><b>变形：</b>[^<>]*</div>)?',
    }
    if japanese:
        accent_span = rf'(?:<span style="{re.escape(_ACCENT_STYLE)}">[⓪①-⑳0-9]+</span>)?'
        playback_span = rf'(?:<span style="{re.escape(_INLINE_SOUND_STYLE)}">{_SOUND_REFERENCE_PATTERN}</span>)?'
        header = rf"{RUBY_TEXT}{accent_span}"
        example = rf"{RUBY_TEXT}(?:<b>{RUBY_TEXT}</b>{RUBY_TEXT})*"
        fragments = {
            "$headword": RUBY_TEXT,
            "$back_header": header,
            "$header_row": _playback_pattern(header, centered=True),
            "$example_row": _playback_pattern("<b>例句：</b>" + example),
            "$origin_row": rf'(?:<div style="font-size:24px; font-weight:700; margin-bottom:8px;">[^<>]*{accent_span}</div>)?',
            "$plain_example": plain_example,
            "$accent": accent_span,
            "$entry_playback": playback_span,
            "$example_playback": playback_span,
            "$reading": rf'(?:<div style="margin-bottom:4px;"><b>读音：</b>{RUBY_TEXT}</div>)?',
            "$loanword_origin": r'(?:<div style="margin-bottom:4px;"><b>词源：</b>[^<>]*</div>)?',
            "$example": example,
            "$inflection": rf"(?:<b>变形：</b>{RUBY_TEXT})?",
        }
    fragments["$entry_audio"] = fragments["$example_audio"] = (
        rf'(?:<div style="margin-bottom:8px;">{_SOUND_REFERENCE_PATTERN}</div>)?'
    )
    pattern = "".join(
        fragments.get(part, r"[^<>]*") if part.startswith("$") else re.escape(part)
        for part in parts
    )
    if template in (JAPANESE_FRONT, JAPANESE_BACK):
        # Accept the previous pale-yellow CSV as well as the current off-white one.
        style = re.escape(JAPANESE_CARD_STYLE).replace("fbfbf7", "(?:fbfbf7|fbf9e9)")
        pattern += rf"(?:{style})?"
    return re.compile(pattern)


FRONT_PATTERN = template_pattern(FRONT)
BACK_PATTERN = template_pattern(BACK)
JAPANESE_FRONT_PATTERN = template_pattern(JAPANESE_FRONT, japanese=True)
JAPANESE_BACK_PATTERN = template_pattern(JAPANESE_BACK, japanese=True)
_PREV_JAPANESE_BACK_PATTERN = template_pattern(_PREV_JAPANESE_BACK, japanese=True)
_TEMPLATE_PATTERNS = {
    "en": [(FRONT_PATTERN, BACK_PATTERN)],
    "ja": [
        (JAPANESE_FRONT_PATTERN, JAPANESE_BACK_PATTERN),
        (JAPANESE_FRONT_PATTERN, template_pattern(_INLINE_AUDIO_JAPANESE_BACK, japanese=True)),
        (JAPANESE_FRONT_PATTERN, template_pattern(_BLOCK_AUDIO_JAPANESE_BACK, japanese=True)),
        (JAPANESE_FRONT_PATTERN, template_pattern(_DUPLICATED_HEADER_JAPANESE_BACK, japanese=True)),
        (JAPANESE_FRONT_PATTERN, template_pattern(_STACKED_EXAMPLE_JAPANESE_BACK, japanese=True)),
        (template_pattern(_CENTERED_EXAMPLE_JAPANESE_FRONT, japanese=True), _PREV_JAPANESE_BACK_PATTERN),
        (template_pattern(_EXAMPLE_ONLY_JAPANESE_FRONT, japanese=True), _PREV_JAPANESE_BACK_PATTERN),
        (template_pattern(_HEADWORD_JAPANESE_FRONT, japanese=True), _PREV_JAPANESE_BACK_PATTERN),
        (template_pattern(_LEGACY_JAPANESE_FRONT, japanese=True), template_pattern(_LEGACY_JAPANESE_BACK, japanese=True)),
    ],
}


def validate_template(contents: bytes, language: Language = "en") -> None:
    """Verify that every row in an uploaded CSV matches the project Anki HTML template."""
    text = contents.decode("utf-8-sig")
    rows = csv.reader(io.StringIO(text, newline=""), strict=True)
    count = 0
    for count, row in enumerate(rows, start=1):
        if len(row) != 2 or not any(
            front.fullmatch(row[0]) and back.fullmatch(row[1]) for front, back in _TEMPLATE_PATTERNS[language]
        ):
            raise ValueError(f"模板第 {count} 行与{LANGUAGE_LABELS[language]}模板的两列 HTML 结构或样式不一致。")
    if count == 0:
        raise ValueError("CSV 模板为空。")


def escape_field(text: str) -> str:
    """Flatten line breaks and HTML-escape a single card field."""
    return escape(re.sub(r"\r\n?|\n", " ", text))


def highlight_example(example: str, focus: str, *, whole_words: bool = True) -> str:
    """Bold the first occurrence of the target, with word boundaries for English."""
    if not focus:
        return escape_field(example)
    left = r"(?<!\w)" if whole_words and focus[0].isalnum() else ""
    right = r"(?!\w)" if whole_words and focus[-1].isalnum() else ""
    match = re.search(left + re.escape(focus) + right, example, flags=re.IGNORECASE if whole_words else 0)
    if match is None:
        return escape_field(example)
    return (
        escape_field(example[:match.start()])
        + "<b>" + escape_field(match.group()) + "</b>"
        + escape_field(example[match.end():])
    )


def render_ruby(annotated: str, *, plain: str | None = None, focus: str = "") -> str:
    """Render only trusted ruby and bold tags, preserving the exact editable base text."""
    parts = display_runs(ruby_parts(annotated))
    text = "".join(base for base, _ in parts)
    if plain is not None and text != plain:
        text, parts = plain, [(plain, "")]

    def render_range(start: int, end: int) -> str:
        output = []
        position = 0
        for base, reading in parts:
            left, right = max(start - position, 0), min(end - position, len(base))
            position += len(base)
            if left >= right:
                continue
            if reading and left == 0 and right == len(base):
                output.append(f"<ruby>{escape_field(base)}<rt>{escape_field(reading)}</rt></ruby>")
            else:
                output.append(escape_field(base[left:right]))
        return "".join(output)

    start = text.find(focus) if focus else -1
    if start < 0:
        return render_range(0, len(text))
    end = start + len(focus)
    return render_range(0, start) + "<b>" + render_range(start, end) + "</b>" + render_range(end, len(text))


def _sound(filename: str | None) -> str:
    if not filename:
        return ""
    reference = f"[sound:{escape(filename)}]"
    return f'<div style="margin-bottom:8px;">{reference}</div>'


def _display_loanword_origin(loanword_origin: str) -> str:
    origin = loanword_origin.strip()
    if not origin or origin == "来源未确认":
        return ""
    cleaned = _ENGLISH_ORIGIN_PREFIX_RE.sub("", origin).strip()
    return cleaned or origin


def _use_loanword_as_headword(entry: str, loanword_origin: str) -> bool:
    return bool(
        _display_loanword_origin(loanword_origin)
        and _KATAKANA_RE.search(entry)
        and not _KANJI_RE.search(entry)
    )


def _japanese_question_headword(entry: str) -> str:
    """Use the noun as the recall cue for a compound like 勉強する."""
    if not entry.endswith("する"):
        return entry
    tokens = japanese_tokens(entry)
    if (
        len(tokens) > 1
        and tokens[-1].surface == "する"
        and tokens[-1].feature.cType == "サ行変格"
        and all(token.feature.pos1 == "名詞" for token in tokens[:-1])
    ):
        return entry.removesuffix("する").rstrip()
    return entry


def render_card(card: Card, *, entry_audio: str | None = None, example_audio: str | None = None) -> tuple[str, str]:
    """Render the established HTML layout, optionally adding Anki sound references."""
    if card.language == "ja":
        entry = "".join(base for base, _ in ruby_parts(card.entry))
        example = "".join(base for base, _ in ruby_parts(card.example))
        accent = display_accent(card.pitch)
        accent_html = f'<span style="{_ACCENT_STYLE}">{accent}</span>' if accent else ""
        if _use_loanword_as_headword(entry, card.loanword_origin):
            back_header = escape_field(entry)
            origin_row = (
                '<div style="font-size:24px; font-weight:700; margin-bottom:8px;">'
                f'{escape_field(_display_loanword_origin(card.loanword_origin))}{accent_html}</div>'
            )
        else:
            back_header = f"{render_ruby(card.entry_reading, plain=entry)}{accent_html}"
            origin_row = ""
        annotated_example = render_ruby(card.example_reading, plain=example, focus=card.focus)
        return (
            JAPANESE_FRONT.substitute(
                entry=escape_field(_japanese_question_headword(entry)),
                plain_example=highlight_example(example, card.focus, whole_words=False),
            ) + JAPANESE_CARD_STYLE,
            JAPANESE_BACK.substitute(
                header_row=_playback_row(back_header, entry_audio, centered=True),
                origin_row=origin_row,
                part_of_speech=escape_field(card.part_of_speech),
                meaning=escape_field(card.meaning),
                inflection="<b>变形：</b>" + render_ruby(card.inflection) if card.inflection else "",
                example_row=_playback_row("<b>例句：</b>" + annotated_example, example_audio),
                translation=escape_field(card.translation),
            ) + JAPANESE_CARD_STYLE,
        )
    return (
        FRONT.substitute(entry=escape_field(card.entry), ipa=escape_field(card.ipa)),
        BACK.substitute(
            entry_audio=_sound(entry_audio),
            part_of_speech=escape_field(card.part_of_speech),
            meaning=escape_field(card.meaning),
            inflection=f'<div style="margin-bottom:10px;"><b>变形：</b>{escape_field(card.inflection)}</div>' if card.inflection else "",
            example=highlight_example(card.example, card.focus),
            example_audio=_sound(example_audio),
            translation=escape_field(card.translation),
        ),
    )


def card_identity(card: Card) -> tuple[str, ...]:
    return tuple(
        " ".join(field.split()).casefold()
        for field in (card.language, card.entry, card.part_of_speech, card.meaning or card.example)
    )


def unique_cards(cards: list[Card]) -> tuple[list[Card], int]:
    seen: set[tuple[str, ...]] = set()
    unique = []
    for index, card in enumerate(cards, start=1):
        if not card.entry or not card.example:
            raise ValueError(f"第 {index} 张卡片需要填写词条和例句。")
        key = card_identity(card)
        if key in seen:
            continue
        seen.add(key)
        unique.append(card)
    return unique, len(cards) - len(unique)


def export_cards(cards: list[Card]) -> tuple[bytes, int]:
    """Serialize cards into UTF-8 BOM CSV bytes while deduplicating identical entries."""
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, quoting=csv.QUOTE_ALL)
    unique, skipped = unique_cards(cards)
    for card in unique:
        writer.writerow(render_card(card))
    return stream.getvalue().encode("utf-8-sig"), skipped
