"""Plan speech requests on the WAV clock and assemble results on the video clock."""

import re
import unicodedata
import wave
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Literal

import webrtcvad

from .furigana import _get_tagger, katakana_to_hiragana
from .languages import Language
from .markdown_source import JAPANESE_CHAR
from .subtitle_language import KANA, filter_subtitle_text
from .video_markdown import Cue, format_empty_ranges, merge_overlap
from .video_media import SAMPLE_RATE, MediaError, Window


# One classification byte per 20 ms. A negative VAD decision is only a hint
# about where to cut. Quiet dialogue and speech over music still go to ASR.
TICKS = 50
FRAME = SAMPLE_RATE // TICKS
MIN_TICKS = 9 * TICKS
TARGET_TICKS = 20 * TICKS
MAX_TICKS = 26 * TICKS
CONTEXT = SAMPLE_RATE // 2
_PAUSE = re.compile(rb"[\x00\x01]{12,}")  # 240 ms
_ENGLISH = re.compile(r"[A-Za-z]+(?:['’][A-Za-z]+)*")


@dataclass(frozen=True)
class Segment:
    span: Window  # disjoint portion of the original WAV owned by this segment
    audio: Window  # request, including context only at forced cuts
    speech_seconds: float
    silent: bool


def _activity(stream: wave.Wave_read) -> bytearray:
    if (stream.getframerate(), stream.getsampwidth(), stream.getnchannels()) != (SAMPLE_RATE, 2, 1):
        raise MediaError("语音分段需要 16 kHz 单声道 PCM 音频。")
    vad = webrtcvad.Vad(2)
    flags = bytearray()
    silence = bytes(FRAME * 2)
    stream.rewind()
    while data := stream.readframes(SAMPLE_RATE):
        for offset in range(0, len(data), len(silence)):
            block = data[offset:offset + len(silence)].ljust(len(silence), b"\0")
            speech = vad.is_speech(block, SAMPLE_RATE)
            flags.append(0 if block == silence else 2 if speech else 1)
    return flags


def _cut(flags: bytearray, start: int) -> tuple[int, bool]:
    remaining = len(flags) - start
    if remaining <= MAX_TICKS:
        return len(flags), False
    # Balance the final pair so a few trailing words never form a tiny request.
    target = start + min(TARGET_TICKS, remaining // 2)
    limit = min(start + MAX_TICKS, len(flags) - MIN_TICKS)
    pauses = _PAUSE.finditer(flags, start + MIN_TICKS, limit)
    centers = ((pause.start() + pause.end()) // 2 for pause in pauses)
    cut = min(centers, key=lambda t: abs(t - target), default=None)
    if cut is not None:
        return cut, False
    return target, True


def plan_audio(stream: wave.Wave_read) -> list[Segment]:
    """Cover every sample exactly once. Only all-zero PCM may bypass speech recognition."""
    flags = _activity(stream)
    total = stream.getnframes()
    if len(flags) != (total + FRAME - 1) // FRAME:
        raise MediaError("音频文件不完整，无法完成分段。")
    result = []
    start = left_pad = 0
    while start < len(flags):
        end, forced = _cut(flags, start)
        right_pad = CONTEXT if forced else 0
        span = Window(start * FRAME, min(end * FRAME, total))
        audio = Window(span.start - left_pad, span.end + right_pad)
        result.append(Segment(span, audio, flags.count(2, start, end) / TICKS, not any(flags[start:end])))
        start, left_pad = end, right_pad
    return result


@dataclass(frozen=True)
class Transcript:
    cue: Cue
    source: Literal["speech", "screen", "missing"]
    uncertain: bool = False


def assess_speech(text: str, segment: Segment, offset_ms: int, language: Language) -> Transcript:
    """Check target-language coverage against active speech, excluding pauses."""
    text, rejected = filter_subtitle_text(text.strip(), language)
    # Conservative minimum density: one Japanese character or half an English word per voiced second.
    if language == "ja":
        units = JAPANESE_CHAR.findall(text)
        sparse = len(units) < segment.speech_seconds
    else:
        units = _ENGLISH.findall(text)
        sparse = len(units) < segment.speech_seconds * 0.5
    cue = Cue(offset_ms + segment.span.start_ms, offset_ms + segment.span.end_ms, text if units else "")
    return Transcript(cue, "speech" if units else "missing", bool(units) and (sparse or rejected))


def _japanese_reading(text: str) -> str:
    """Compare the spoken form so kana/kanji spelling differences don't hide agreement."""
    normalized = unicodedata.normalize("NFKC", text)
    reading = "".join(token.feature.kana or token.surface for token in _get_tagger()(normalized))
    return "".join(char for char in katakana_to_hiragana(reading) if char.isalnum())


def _corresponding_dialogue(speech: str, visual: str, language: Language) -> bool:
    if language == "ja":
        left, right = _japanese_reading(speech), _japanese_reading(visual)
        minimum, contiguous, agreement = 8, 5, 0.65
    else:
        left, right = _ENGLISH.findall(speech.casefold()), _ENGLISH.findall(visual.casefold())
        minimum, contiguous, agreement = 6, 3, 0.70
    match = SequenceMatcher(None, left, right, autojunk=False)
    blocks = match.get_matching_blocks()
    return (
        sum(block.size for block in blocks) >= minimum
        and max(block.size for block in blocks) >= contiguous
        and match.ratio() >= agreement
    )


def _combined_visual_text(screen: list[Transcript], language: Language) -> str:
    parts = []
    previous = ""
    for item in screen:
        if not item.cue.text:
            continue
        parts.append(merge_overlap(previous, item.cue.text, language, screen=True) if previous else item.cue.text)
        previous = item.cue.text
    return " ".join(parts)


def screen_matches_speech(speech: Transcript, screen: list[Transcript], language: Language) -> bool:
    """Return True when non-empty screen captions correspond to the spoken ASR transcript."""
    if speech.source != "speech" or not speech.cue.text:
        return False
    visual_text = _combined_visual_text(screen, language)
    if not visual_text:
        return False
    if language == "en":
        anchor = " ".join(_ENGLISH.findall(speech.cue.text.casefold()))
        visual = " ".join(_ENGLISH.findall(visual_text.casefold()))
        if anchor and len(visual) > len(anchor) and f" {anchor} " in f" {visual} ":
            return True
        return _corresponding_dialogue(speech.cue.text, visual_text, language)
    anchor = "".join(c for c in speech.cue.text if c.isalnum())
    visual = "".join(c for c in visual_text if c.isalnum())
    if anchor and anchor in visual and len(visual) > len(anchor):
        return True
    return _corresponding_dialogue(speech.cue.text, visual_text, language)


def select_transcript(
    speech: Transcript,
    screen: list[Transcript],
    language: Language,
    *,
    prefer_matching_screen: bool = False,
) -> list[Transcript]:
    """Never erase usable ASR just because OCR produced a longer, unrelated string."""
    if not any(item.cue.text for item in screen):
        return [speech]
    if speech.source == "missing":
        return screen
    has_missing = any(not item.cue.text for item in screen)
    visual_text = _combined_visual_text(screen, language)
    if language == "en":
        anchor = " ".join(_ENGLISH.findall(speech.cue.text.casefold()))
        visual = " ".join(_ENGLISH.findall(visual_text.casefold()))
        if anchor and len(visual) > len(anchor) and f" {anchor} " in f" {visual} ":
            return screen
        if (speech.uncertain or prefer_matching_screen) and _corresponding_dialogue(speech.cue.text, visual_text, language):
            return screen
        return [speech]

    anchor = "".join(c for c in speech.cue.text if c.isalnum())
    visual = "".join(c for c in visual_text if c.isalnum())
    # Kanji alone can also be a Chinese mistranscription. Prefer clear Japanese
    # captions when the recognizer could not establish the selected language.
    if not has_missing and not KANA.search(anchor) and KANA.search(visual):
        return screen
    if anchor and anchor in visual and len(visual) > len(anchor):
        return screen
    if (speech.uncertain or prefer_matching_screen) and _corresponding_dialogue(speech.cue.text, visual_text, language):
        return screen
    return [speech]


def assemble(
    plan: list[Segment], results: dict[int, list[Transcript]], language: Language,
) -> tuple[list[Cue], list[str]]:
    """Serialize in timeline order, regardless of worker completion order."""
    cues: list[Cue] = []
    recovered, missing, uncertain = [], [], []
    previous = None
    for index, segment in enumerate(plan):
        for item in results[index]:
            cue = item.cue
            period = (cue.start_ms, cue.end_ms)
            if item.source == "missing":
                missing.append(period)
            elif item.source == "screen":
                recovered.append(period)
            elif item.uncertain:
                uncertain.append(period)
            # Only forced cuts share audio. Adjacent OCR sheets can also show
            # the same caption, even when separated by a natural speech pause.
            text = cue.text
            if previous and previous.source == item.source:
                if item.source == "screen" or segment.audio.start < segment.span.start:
                    text = merge_overlap(previous.cue.text, text, language, screen=item.source == "screen")
                if not text:
                    last = cues[-1]
                    cues[-1] = Cue(last.start_ms, cue.end_ms, last.text)
                    previous = item
                    continue
            cues.append(Cue(*period, text))
            previous = item

    notices = []
    if recovered:
        notices.append(f"以下时间段已自动通过画面字幕补全：{format_empty_ranges(recovered)}。")
    if missing:
        notices.append(f"以下时间段未识别到有效语音或画面字幕：{format_empty_ranges(missing)}。")
    if uncertain:
        notices.append(f"以下时间段识别不完整或存在语种异常，请核对原视频：{format_empty_ranges(uncertain)}。")
    return cues, notices
