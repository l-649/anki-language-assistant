"""SRT parsing, time-range filtering, ASR overlap deduplication, and Markdown rendering."""

import html
import math
import re
from difflib import SequenceMatcher
from dataclasses import dataclass

from .markdown_source import plain_text, sentence_boundaries
from .languages import Language


TIME = r"\d{2,}:\d{2}:\d{2}[,.]\d{3}"
SRT_TIMES = re.compile(rf"^({TIME})\s+-->\s+({TIME})(?:\s|$)")
SUBTITLE_TAGS = re.compile(r"</?(?:b|i|u|font|span)(?=[\s>/])[^>]*>", re.IGNORECASE)
MARKDOWN_CHARACTERS = re.compile(r"""([\\\x60*_{}\[\]<>~#])""")
MARKDOWN_BLOCKS = re.compile(r"^(?:#{1,6}\s|[-+=]{1,3}(?:\s|$)|\d+[.)]\s)")
WORD = re.compile(r"[^\W_]+(?:['’][^\W_]+)*")
PLAIN_SECONDS = re.compile(r"^\d+(?:\.\d+)?$")
MINUTES_SECONDS = re.compile(r"^(\d+):(\d{1,2}(?:\.\d+)?)$")
HOURS_MINUTES_SECONDS = re.compile(r"^(\d+):(\d{1,2}):(\d{1,2}(?:\.\d+)?)$")
MAX_TIME_SECONDS = 359_999.0
EMPTY_ASR_PLACEHOLDER = "（该时间段未识别到可用字幕）"


@dataclass(frozen=True)
class Cue:
    """A timestamped subtitle or transcript segment."""

    start_ms: int
    end_ms: int
    text: str


def parse_time_seconds(value: float | int | str | None, *, label: str = "时间") -> float | None:
    """Parse seconds or [HH:]MM:SS[.fff] into non-negative seconds."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{label}格式不正确，请输入秒数（如 90）或 分:秒（如 01:30）。")
    if isinstance(value, (int, float)):
        if not math.isfinite(value) or value < 0:
            raise ValueError(f"{label}不能为负数，请输入有效秒数。")
        if value > MAX_TIME_SECONDS:
            raise ValueError(f"{label}超出允许范围。")
        return round(float(value), 3)
    if not isinstance(value, str):
        raise ValueError(f"{label}格式不正确，请输入秒数（如 90）或 分:秒（如 01:30）。")

    raw = value.strip().replace("：", ":")
    if not raw:
        return None
    if ":" in raw:
        if match := HOURS_MINUTES_SECONDS.fullmatch(raw):
            hours, minutes, seconds = int(match[1]), int(match[2]), float(match[3])
            if minutes >= 60 or seconds >= 60:
                raise ValueError(f"{label}中的分钟和秒数须小于 60，例如 01:02:30。")
            total = hours * 3600 + minutes * 60 + seconds
        elif match := MINUTES_SECONDS.fullmatch(raw):
            minutes, seconds = int(match[1]), float(match[2])
            if seconds >= 60:
                raise ValueError(f"{label}中的秒数须小于 60，例如 01:30。")
            total = minutes * 60 + seconds
        else:
            raise ValueError(f"{label}格式不正确，请输入秒数（如 90）或 分:秒（如 01:30）。")
    elif PLAIN_SECONDS.fullmatch(raw):
        total = float(raw)
    else:
        raise ValueError(f"{label}格式不正确，请输入秒数（如 90）或 分:秒（如 01:30）。")

    if not math.isfinite(total) or total > MAX_TIME_SECONDS:
        raise ValueError(f"{label}超出允许范围。")
    return round(total, 3)


def parse_time_range(
    start: float | int | str | None,
    end: float | int | str | None,
) -> tuple[float | None, float | None]:
    """Validate and normalize an optional [start, end] time range in seconds."""
    start_sec = parse_time_seconds(start, label="开始时间")
    end_sec = parse_time_seconds(end, label="结束时间")
    if end_sec is not None:
        effective_start = 0.0 if start_sec is None else start_sec
        if end_sec <= effective_start:
            if start_sec is None:
                raise ValueError("结束时间必须大于 0 秒。")
            raise ValueError("结束时间必须大于开始时间。")
    if start_sec == 0.0 and end_sec is None:
        start_sec = None
    return start_sec, end_sec


def format_time_seconds(seconds: float) -> str:
    """Format seconds as MM:SS or HH:MM:SS (with fractional seconds when non-zero)."""
    total_ms = max(0, round(seconds * 1000))
    whole_seconds, millis = divmod(total_ms, 1000)
    minutes, sec = divmod(whole_seconds, 60)
    hours, minutes = divmod(minutes, 60)
    base = f"{hours:02d}:{minutes:02d}:{sec:02d}" if hours else f"{minutes:02d}:{sec:02d}"
    if millis:
        return f"{base}.{millis:03d}".rstrip("0")
    return base


def format_time_range(start_seconds: float | None, end_seconds: float | None) -> str | None:
    """Return a concise human-readable time range label, or None if unbounded."""
    if start_seconds is None and end_seconds is None:
        return None
    if start_seconds is not None and end_seconds is not None:
        return f"{format_time_seconds(start_seconds)} – {format_time_seconds(end_seconds)}"
    if start_seconds is not None:
        return f"{format_time_seconds(start_seconds)} 起"
    return f"00:00 – {format_time_seconds(end_seconds)}"


def format_empty_ranges(ranges_ms: list[tuple[int, int]]) -> str:
    """Merge adjacent/overlapping millisecond intervals and format them as readable time spans."""
    if not ranges_ms:
        return ""
    merged: list[list[int]] = []
    for start_ms, end_ms in sorted(ranges_ms):
        if merged and start_ms <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end_ms)
        else:
            merged.append([start_ms, end_ms])
    return "、".join(
        f"{format_time_seconds(start_ms / 1000)} – {format_time_seconds(end_ms / 1000)}"
        for start_ms, end_ms in merged
    )


def filter_cues_by_time(
    cues: list[Cue],
    start_seconds: float | None = None,
    end_seconds: float | None = None,
) -> list[Cue]:
    """Keep subtitle cues overlapping the requested [start_seconds, end_seconds] window."""
    if start_seconds is None and end_seconds is None:
        return cues
    start_ms = round(start_seconds * 1000) if start_seconds is not None else None
    end_ms = round(end_seconds * 1000) if end_seconds is not None else None
    filtered: list[Cue] = []
    for cue in cues:
        if start_ms is not None:
            if cue.end_ms < start_ms or (cue.end_ms == start_ms and cue.start_ms < start_ms):
                continue
        if end_ms is not None:
            if cue.start_ms > end_ms or (cue.start_ms == end_ms and cue.end_ms > end_ms):
                continue
        filtered.append(cue)
    return filtered


def join_subtitle_text(parts: list[str], language: Language) -> str:
    if language == "en":
        return " ".join(parts)
    combined = ""
    for part in parts:
        part = part.strip()
        if combined and part and combined[-1].isascii() and combined[-1].isalnum() and part[0].isascii() and part[0].isalnum():
            combined += " "
        combined += part
    return combined


def parse_srt(raw: str, language: Language = "en") -> list[Cue]:
    """Parse SRT text into chronologically sorted Cue records."""
    cues: list[Cue] = []
    for block in re.split(r"\n[ \t]*\n", raw.replace("\r\n", "\n").strip()):
        lines = block.splitlines()
        for index, line in enumerate(lines[:2]):
            if match := SRT_TIMES.match(line.strip()):
                start, end = (_milliseconds(value) for value in match.groups())
                text = html.unescape(SUBTITLE_TAGS.sub("", join_subtitle_text(lines[index + 1:], language)))
                if text.strip() and end >= start:
                    cues.append(Cue(start, end, plain_text(text)))
                break
    return sorted(cues, key=lambda cue: cue.start_ms)


def _milliseconds(value: str) -> int:
    hours, minutes, seconds, millis = map(int, re.split(r"[:,.]", value))
    return ((hours * 60 + minutes) * 60 + seconds) * 1000 + millis


def _timestamp(milliseconds: int) -> str:
    seconds, millis = divmod(milliseconds, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{millis:03d}"


def _shared_units(left: list[str], right: list[str], minimum: int, maximum: int, screen: bool) -> int:
    available = min(len(left), len(right))
    # Allow a short match only for an entire caption.
    if screen:
        minimum = max(1, min(minimum, available))
    for size in range(min(maximum, available), minimum - 1, -1):
        if left[-size:] == right[:size]:
            return size
    return 0


def merge_overlap(previous: str, current: str, language: Language = "en", *, screen: bool = False) -> str:
    """Match a brief audio overlap or a full caption persisting across screenshots."""
    if language == "ja":
        # Match across punctuation changes while retaining the original typography.
        left = [c for c in previous if c.isalnum()]
        positions = [i for i, c in enumerate(current) if c.isalnum()]
        right = [current[i] for i in positions]
        size = _shared_units(left, right, 4, 80 if screen else 12, screen)
        if not size:
            if screen:
                # A short, complete caption can persist across a sheet boundary.
                sentences = list(re.finditer(r"[^。！？!?]+[。！？!?]*", previous))
                first = re.match(r"[^。！？!?]+[。！？!?]+", current)
                if sentences and first:
                    last_key = "".join(c for c in sentences[-1].group() if c.isalnum())
                    first_key = "".join(c for c in first.group() if c.isalnum())
                    near_match = min(len(last_key), len(first_key)) >= 8 and (
                        SequenceMatcher(None, last_key, first_key, autojunk=False).ratio() >= 0.90
                    )
                    if last_key and (last_key == first_key or near_match):
                        return current[first.end():]
            return current
        rest = current[positions[size - 1] + 1:]
        if previous.rstrip().endswith(("。", "！", "？", "!", "?", "、")):
            rest = rest.lstrip("。！？!?、 ")
        return rest

    left = [match.group().replace("’", "'").casefold() for match in WORD.finditer(previous)]
    words = list(WORD.finditer(current))
    right = [match.group().replace("’", "'").casefold() for match in words]
    size = _shared_units(left, right, 2, 40 if screen else 6, screen)
    if not size:
        return current
    return current[words[size].start():] if size < len(words) else ""


def _markdown(text: str) -> str:
    escaped = MARKDOWN_CHARACTERS.sub(r"\\\1", text)
    if match := MARKDOWN_BLOCKS.match(escaped):
        end = len(match.group().rstrip()) - 1
        escaped = escaped[:end] + "\\" + escaped[end:]
    return escaped


def render_documents(
    title: str,
    cues: list[Cue],
    from_audio: bool,
    language: Language = "en",
    *,
    start_seconds: float | None = None,
    end_seconds: float | None = None,
) -> dict[str, str]:
    """Render both reading-oriented and timestamped subtitle Markdown documents."""
    heading = f"# {_markdown(plain_text(title))}\n\n"
    label = "识别片段时间范围" if from_audio else "原字幕时间戳"
    if range_label := format_time_range(start_seconds, end_seconds):
        label = f"{label} · 截取范围：{range_label}"
    subtitles = [heading + f"> {label}"]
    groups: list[list[str]] = []
    previous_end: int | None = None
    for cue in cues:
        period = f"{_timestamp(cue.start_ms)} → {_timestamp(cue.end_ms)}"
        if not cue.text.strip():
            if from_audio:
                subtitles.append(f"### {period}\n\n{EMPTY_ASR_PLACEHOLDER}")
            continue
        if previous_end is None or cue.start_ms - previous_end >= 1500:
            groups.append([])
        groups[-1].append(cue.text)
        previous_end = max(cue.end_ms, previous_end or 0)
        subtitles.append(f"### {period}\n\n{_markdown(cue.text)}")
    paragraphs: list[str] = []
    for group in groups:
        text = plain_text(join_subtitle_text(group, language))
        boundaries = sentence_boundaries(text, language)
        for offset in range(0, len(boundaries) - 1, 4):
            start = boundaries[offset]
            end = boundaries[min(offset + 4, len(boundaries) - 1)]
            paragraphs.append(_markdown(text[start:end].strip()))
    return {
        "reading": heading + "\n\n".join(paragraphs) + "\n",
        "subtitles": "\n\n".join(subtitles) + "\n",
    }
