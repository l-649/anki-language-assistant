"""Local quality checks for short DeepSeek pronunciation clips."""

import io
import math
import re
import wave
from statistics import StatisticsError, correlation


class UnusableClip(Exception):
    """A new synthesis may resolve this issue. Never save or truncate suspect speech."""


_STAGE_DIRECTION = re.compile(
    r"[（(【\[]\s*(?:笑(?:い|声)?|大笑い|笑い声|拍手|音楽|雑音|咳|BGM|"
    r"わらい(?:ごえ)?|はくしゅ|おんがく|ざつおん|laugh(?:s|ing|ter)?|giggles?|chuckles?|music|noise|applause)\s*[）)】\]]", re.I,
)


def speech_text(text: str) -> str:
    """Omit non-verbal transcript cues without touching the source sentence."""
    text = _STAGE_DIRECTION.sub(" ", text)
    text = re.sub(r"([ぁ-ゖァ-ヶー]{1,40})[（(\[]\1[）)\]]", r"\1", text)
    text = re.sub(r"(?<=[ぁ-ヿ一-鿿]) +(?=[ぁ-ヿ一-鿿、。！？])", "", text)
    text = re.sub(r"\s+([.,!?])", r"\1", text)
    text = re.sub(r"([!?！？])[!?！？]+", r"\1", text)
    text = re.sub(r"(?:…+|\.{3,})", " ", text)
    return " ".join(text.split()) if any(c.isalnum() for c in text) else ""


def _duration_limit(text: str) -> float:
    # Generous upper bounds, with extra room for numbers and acronyms.
    kana = len(re.findall(r"[ぁ-ゖァ-ヶー]", text))
    latin = len(re.findall(r"[a-z]", text, re.I))
    other = sum(c.isalnum() for c in text) - kana - latin
    pauses = len(re.findall(r"[、。！？.,!?;:]", text))
    return 1.05 + kana * .32 + latin * .21 + max(0, other) * .92 + pauses * .42 + .4 * sum(c.isupper() for c in text)


def _repeated_phrase(energy: list[float], active: list[int], text: str) -> bool:
    """Detect two near-identical volume envelopes separated by a pause."""
    letters = "".join(c for c in text.casefold() if c.isalnum())
    if not letters or letters in (letters + letters)[1:-1]:
        return False  # e.g. いろいろ, bye-bye
    a, b = max(zip(active, active[1:]), key=lambda pair: pair[1] - pair[0])
    if b - a < 9:
        return False
    left, right = energy[active[0]:a + 1], energy[b:active[-1] + 1]
    length = min(len(left), len(right))
    if length < 12 or max(len(left), len(right)) > 1.2 * length:
        return False

    try:
        # A longer trailing release need not indicate a different phrase.
        if correlation(left[:length], right[:length]) > .92:
            return True
        return len(left) != len(right) and correlation(
            [left[i * len(left) // length] for i in range(length)],
            [right[i * len(right) // length] for i in range(length)],
        ) > .93
    except StatisticsError:
        return False


def read_pcm(wav: bytes) -> tuple[memoryview, int]:
    try:
        with wave.open(io.BytesIO(wav), "rb") as stream:
            rate = stream.getframerate()
            if stream.getsampwidth() != 2 or stream.getnchannels() != 1 or rate < 8000:
                raise UnusableClip("音频规格异常")
            # Streaming WAV headers can report a placeholder frame count.
            return memoryview(stream.readframes(len(wav) // 2)).cast("h"), rate
    except (wave.Error, ValueError, EOFError, TypeError) as error:
        raise UnusableClip("音频数据不完整") from error


def speech_window(wav: bytes, text: str) -> tuple[float, float]:
    """Locate speech in 20 ms energy windows and reject implausible timing before encoding."""
    samples, rate = read_pcm(wav)
    block = rate // 50
    energy = []
    for offset in range(0, len(samples), block):
        frame = samples[offset:offset + block]
        energy.append(math.sqrt(sum(x * x for x in frame) / len(frame)))
    threshold = max(90, max(energy, default=0) * .025)
    active = [i for i, level in enumerate(energy) if level >= threshold]
    if len(active) < 4:
        raise UnusableClip("有效声音过短或静音")
    start, end = active[0] * block / rate, (active[-1] + 1) * block / rate
    if end - start > _duration_limit(text):
        raise UnusableClip("发音异常偏长，可能有多读")
    # A detached burst after a long pause often indicates an extra utterance.
    gap_limit = 1.35 if re.search(r"[、。！？.,!?;:]\s*\S", text) else .75
    if any((b - a - 1) * block / rate > gap_limit for a, b in zip(active, active[1:])):
        raise UnusableClip("发音存在异常间隔")
    if _repeated_phrase(energy, active, text):
        raise UnusableClip("疑似重复朗读")
    # Keep quiet consonants, breath and a short natural release at either edge.
    return max(0, start - .14), end + .18
