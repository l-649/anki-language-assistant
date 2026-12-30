"""Small, deterministic 16 kHz PCM fixtures for the video pipeline."""

import wave
from pathlib import Path

from anki_app.video_media import SAMPLE_RATE


# Continuous square wave with no pause. Actual ASR responses are mocked.
TONE = (b"\x00\x10" * 20 + b"\x00\xf0" * 20) * (SAMPLE_RATE // 40)
SILENCE = bytes(SAMPLE_RATE * 2)


def write_pcm(output: Path, data: bytes) -> None:
    with wave.open(str(output), "wb") as wav:
        wav.setparams((1, 2, SAMPLE_RATE, 0, "NONE", "not compressed"))
        wav.writeframes(data)
