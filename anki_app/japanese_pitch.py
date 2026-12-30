"""Conservative Tokyo pitch-accent adjustments for isolated, short kana readings."""

import math
import re
import unicodedata
from operator import mul
from statistics import median
from typing import NamedTuple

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


def parse_accent(reading: str, pitch: str) -> Accent | None:
    """Accept a single accent number and count contracted kana as one mora."""
    match = _accent_label(pitch)
    if not match or not re.fullmatch(r"[ぁ-ゖァ-ヶー]+", reading):
        return None
    moras = len(re.sub("[ぁぃぅぇぉゃゅょゎァィゥェォャュョヮ]", "", reading))
    drop = int(match[1])
    if not 2 <= moras <= 8 or drop > moras:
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


def pitch_filter(samples: memoryview, rate: int, accent: Accent) -> str:
    """Estimate the contrast between accent regions, leaving uncertain speech alone."""
    track = _pitch_track(samples, rate)
    voiced = [i for i, hz in enumerate(track) if hz]
    if len(voiced) < 3 * accent.moras:
        return ""
    start, end = voiced[0], voiced[-1] + 1
    span = (end - start) / accent.moras
    if not 4 <= span <= 18:
        return ""

    # A final drop is only audible with a following particle. Do not append one.
    high_start = 0 if accent.drop == 1 else 1
    high_end = accent.drop or accent.moras
    edges = sorted({0, high_start, high_end, accent.moras})
    regions = []
    for left, right in zip(edges, edges[1:]):
        lo = start + round(left * span)
        hi = start + round(right * span)
        values = [hz for hz in track[lo:hi] if hz]
        if len(values) < max(3, (hi - lo) // 3):
            return ""
        regions.append((lo, left == high_start, median(values)))

    high = next(hz for _, raised, hz in regions if raised)
    low = max(hz for _, raised, hz in regions if not raised)
    contrast = 12 * math.log2(high / low)
    # Check the two adjacent moras at the expected drop. A later low ending
    # can otherwise mask a rise at the very point where the voice should fall.
    if 0 < accent.drop < accent.moras:
        boundary = start + round(accent.drop * span)
        before = [hz for hz in track[boundary - round(span):boundary] if hz]
        after = [hz for hz in track[boundary:boundary + round(span)] if hz]
        if min(len(before), len(after)) >= 4:
            rise = 12 * math.log2(median(after) / median(before))
            if 4 < rise < 9:
                raise UnusableClip("词条音高走势与标注的下降位置明显不符")
    if contrast >= 1.5 or contrast < -6:
        return ""

    # Keep small natural variations. Limit each region's shift to two semitones.
    shift = min(2.0, (3 - contrast) / 2)
    scales = []
    for frame, raised, hz in regions:
        change = shift if raised else min(0.0, 12 * math.log2(low / hz) - shift)
        scales.append((frame, 2 ** (change / 12)))
    # Windows are 45 ms wide with a 15 ms hop. Update at the centre of each window.
    commands = ";".join(f"{frame * .015 + .0225:.4f} rubberband pitch {scale:.5f}"
                        for frame, scale in scales[1:])
    return (f"asetnsamples=n={round(rate * .01)},asendcmd=c='{commands}',"
            f"rubberband=pitch={scales[0][1]:.5f}:window=short:formant=preserved:pitchq=consistency")
