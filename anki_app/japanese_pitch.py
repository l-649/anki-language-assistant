"""Tokyo accent labels and non-destructive checks for isolated readings."""

import math
import re
import unicodedata
from operator import mul
from statistics import median
from typing import NamedTuple

from .furigana import katakana_to_hiragana, ruby_parts, word_features
from .speech_quality import UnusableClip


class Accent(NamedTuple):
    moras: int
    drop: int


def _accent_label(pitch: str) -> re.Match[str] | None:
    label = unicodedata.normalize("NFKC", pitch).strip().replace("〇", "0")
    label = label.removeprefix("东京式音调:").removeprefix("東京式音調:").strip()
    return re.fullmatch(r"([0-9]{1,2})(?:型|\s*\(?(平板型|[頭头中尾]高型)\)?)?", label)


def display_accent(pitch: str) -> str:
    """Display a single, whole-entry accent as a number, without its type label."""
    match = _accent_label(pitch)
    if not match:
        return ""
    number = int(match[1])
    if number == 0:
        return "⓪"
    return chr(0x2460 + number - 1) if number <= 20 else str(number)


def _mora_count(reading: str) -> int:
    return len(re.sub("[ぁぃぅぇぉゃゅょゎァィゥェォャュョヮ]", "", reading))


def headword_accent(entry: str, annotated: str, suggested: str) -> str:
    """Resolve newly generated dictionary headwords, preserving contextual choices."""
    parts = ruby_parts(annotated)
    if "".join(base for base, _ in parts) != entry:
        return suggested
    kana = katakana_to_hiragana("".join(reading or base for base, reading in parts))
    if not re.fullmatch(r"[ぁ-ゖー]+", kana):
        return suggested
    # Inflected forms can have a different accent even with the same spelling.
    matches = [
        feature for feature in word_features(entry)
        if katakana_to_hiragana(feature.kana) == kana
        and feature.cForm in {"*", "終止形-一般"}
        and feature.pos1 not in {"記号", "補助記号", "接頭辞", "接尾辞"}
        and feature.pos2 != "固有名詞"
    ]
    if len({feature.lemma for feature in matches}) != 1:
        return suggested
    labels = {feature.aType for feature in matches}
    if len(labels) != 1:
        return suggested
    label = labels.pop()
    if not label or not re.fullmatch(r"[0-9]+(?:,[0-9]+)*", label):
        return suggested
    moras = _mora_count(kana)
    options = [display_accent(n) for n in label.split(",") if int(n) <= moras]
    if not options:
        return suggested
    model_choice = display_accent(suggested)
    return model_choice if model_choice in options else options[0]


def parse_accent(reading: str, pitch: str, *, for_synthesis: bool = False) -> Accent | None:
    """Accept a single accent number and count contracted kana as one mora."""
    match = _accent_label(pitch)
    if not match or not re.fullmatch(r"[ぁ-ゖァ-ヶー]+", reading):
        return None
    moras = _mora_count(reading)
    drop = int(match[1])
    if moras < 1 or drop > moras or (not for_synthesis and not 2 <= moras <= 8):
        return None
    kind = {0: "平板型", 1: "头高型", moras: "尾高型"}.get(drop, "中高型")
    if match[2] and match[2].replace("頭", "头") != kind:
        return None
    return Accent(moras, drop)


def _fundamental(frame: list[float], rate: float) -> float | None:
    # Normalized autocorrelation, with enough samples for at least two periods.
    mean = sum(frame) / len(frame)
    centered = [x - mean for x in frame]
    low, high = int(rate / 430), int(rate / 80)
    ref = centered[:-high]
    energy = sum(x * x for x in ref)
    if energy < 300**2 * len(ref):
        return None
    scores = []
    for lag in range(low, high + 1):
        shifted = centered[lag:lag + len(ref)]
        power = sum(map(mul, shifted, shifted))
        scores.append(sum(map(mul, ref, shifted)) / math.sqrt(energy * power) if power else 0)
    # Prefer the first strong peak over its longer-period multiples.
    threshold = max(.70, max(scores) - .08)
    for i in range(1, len(scores) - 1):
        if scores[i] >= threshold and scores[i - 1] < scores[i] >= scores[i + 1]:
            return rate / (i + low)
    return None


def _pitch_track(samples: memoryview, rate: int) -> list[float | None]:
    step = max(1, rate // 6000)
    reduced = [sum(samples[i:i + step]) / step for i in range(0, len(samples), step)]
    hz = rate / step
    width = round(hz * .045)
    return [_fundamental(reduced[i:i + width], hz)
            for i in range(0, len(reduced) - width + 1, round(hz * .015))]


def check_pitch(samples: memoryview, rate: int, accent: Accent) -> None:
    """Reject only clear reversals. Timing is estimated, never used to reshape audio."""
    # Final drops need a following particle. Only test a two-mora rise or an internal drop.
    rising = accent.drop in (0, accent.moras)
    if rising and accent.moras != 2:
        return
    track = _pitch_track(samples, rate)
    voiced = [i for i, hz in enumerate(track) if hz]
    if len(voiced) < 3 * accent.moras:
        return
    start, end = voiced[0], voiced[-1] + 1
    span = (end - start) / accent.moras
    if not 4 <= span <= 18:
        return
    boundary = start + round((1 if rising else accent.drop) * span)
    before = [hz for hz in track[boundary - round(span):boundary] if hz]
    after = [hz for hz in track[boundary:boundary + round(span)] if hz]
    if min(len(before), len(after)) < 4:
        return
    change = 12 * math.log2(median(after) / median(before))
    # Larger jumps can be octave errors in the pitch estimator.
    reversal = -change if rising else change
    if 4 < reversal < 9:
        raise UnusableClip("词条音高走势与标注明显不符")
