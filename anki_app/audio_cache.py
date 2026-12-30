"""Generate and cache reusable pronunciation clips for Anki cards."""

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from weakref import WeakValueDictionary

from .cards import Card
from .deepseek import Voice, synthesize_speech
from .furigana import annotate_text, ruby_parts
from .japanese_pitch import Accent, parse_accent, pitch_filter
from .languages import Language
from .speech_quality import UnusableClip, read_pcm, speech_text, speech_window


AUDIO_FILENAME = re.compile(r"anki-tts-[a-f0-9]{64}\.mp3")


class AudioCacheError(Exception):
    def __init__(self, message: str, status_code: int = 500):
        super().__init__(message)
        self.status_code = status_code


def _spoken_text(original: str, annotated: str, language: Language) -> str:
    """Use Japanese readings when they correspond exactly to the source text."""
    if language == "ja":
        parts = ruby_parts(annotated)
        if "".join(base for base, _ in parts) != original:
            parts = annotate_text(original)
        original = "".join(reading or base for base, reading in parts)
    return speech_text(original)


def card_audio_texts(card: Card, *, include_example: bool = True) -> dict[str, str]:
    entry = _spoken_text(card.entry, card.entry_reading, card.language)
    if card.language == "ja":
        entry = entry.strip("～〜 ")
    texts = {"entry": entry}
    if include_example:
        texts["example"] = _spoken_text(card.example, card.example_reading, card.language)
    return texts


def _entry_accent(card: Card, kind: str, text: str) -> Accent | None:
    if card.language == "ja" and kind == "entry":
        return parse_accent(text, card.pitch)
    return None


def _to_mp3(wav: bytes, ffmpeg: str, text: str, accent: Accent | None = None) -> bytes:
    """Convert synthesized WAV to widely supported Anki media."""
    start, end = speech_window(wav, text)
    filters = f"atrim=start={start:.3f}:end={end:.3f},highpass=f=65,afftdn=nr=6:nf=-45"
    adjustment = pitch_filter(*read_pcm(wav), accent) if accent else ""

    def encode(chain: str):
        return subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-i", "pipe:0",
             "-af", chain, "-codec:a", "libmp3lame", "-q:a", "5", "-f", "mp3", "pipe:1"],
            input=wav, capture_output=True, check=True, timeout=60,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    try:
        try:
            response = encode(f"{adjustment},{filters}" if adjustment else filters)
        except subprocess.CalledProcessError as error:
            if not adjustment or b"No such filter" not in (error.stderr or b""):
                raise
            response = encode(filters)
    except (OSError, subprocess.SubprocessError) as error:
        raise AudioCacheError("无法转换发音音频，请检查 FFmpeg 后重试。") from error
    if not response.stdout:
        raise AudioCacheError("FFmpeg 未生成可用的发音音频。")
    return response.stdout


def _generate_clip(text: str, voice: Voice, ffmpeg: str, accent: Accent | None) -> bytes:
    retry = True
    while True:
        try:
            return _to_mp3(synthesize_speech(text, voice), ffmpeg, text, accent)
        except UnusableClip as error:
            if not retry:
                raise AudioCacheError(f"{error}，已自动重试一次。请检查读音或更换音色。", 502) from error
            retry = False


def _save(path: Path, data: bytes) -> None:
    temporary = NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False)
    try:
        with temporary:
            temporary.write(data)
        os.replace(temporary.name, path)
    finally:
        Path(temporary.name).unlink(missing_ok=True)


class AudioCache:
    def __init__(self, folder: Path):
        self.folder = folder
        self._locks = WeakValueDictionary()
        self._locks_guard = Lock()

    def _filename(self, text: str, language: Language, voice: Voice, accent: Accent | None) -> str:
        key = ["deepseek-mp3-v1", language, voice, text]
        if accent:
            key.append(f"tokyo-v1-{accent.drop}")
        identity = json.dumps(key, ensure_ascii=False)
        digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        return f"anki-tts-{digest}.mp3"

    def media_path(self, filename: str) -> Path | None:
        if not AUDIO_FILENAME.fullmatch(filename):
            return None
        path = self.folder / filename
        try:
            if path.is_file() and path.stat().st_size > 0:
                return path
        except OSError:
            pass
        return None

    def _current(self, filename: str) -> str | None:
        # Re-recordings need a new immutable URL and Anki media name. Existing
        # clips remain readable while a new recording is being generated.
        pointer = self.folder / (filename + ".current")
        if pointer.is_file():
            try:
                updated = pointer.read_text(encoding="ascii")
                if self.media_path(updated):
                    return updated
            except (OSError, UnicodeError):
                pass
        return filename if self.media_path(filename) else None

    def card_status(self, card: Card, voice: Voice, *, include_example: bool = True) -> dict[str, str | None]:
        status = {}
        for kind, text in card_audio_texts(card, include_example=include_example).items():
            accent = _entry_accent(card, kind, text)
            filename = self._filename(text, card.language, voice, accent)
            status[kind] = self._current(filename) if text else None
        return status

    def generate_card(
        self, card: Card, voice: Voice, ffmpeg: str | None, *, include_example: bool = True,
        regenerate: str | None = None,
    ) -> dict[str, str | None]:
        texts = card_audio_texts(card, include_example=include_example)
        if not any(texts.values()) or (regenerate and not texts.get(regenerate)):
            raise AudioCacheError("请先填写需要朗读的词条或例句。", 400)
        for kind, text in texts.items():
            if text and (not regenerate or regenerate == kind):
                accent = _entry_accent(card, kind, text)
                self._ensure(text, card.language, voice, ffmpeg, accent, refresh=bool(regenerate))
        return self.card_status(card, voice, include_example=include_example)

    def _ensure(
        self, text: str, language: Language, voice: Voice, ffmpeg: str | None, accent: Accent | None, *, refresh: bool,
    ) -> None:
        filename = self._filename(text, language, voice, accent)
        # Hold a strong reference while waiting or recording. Idle locks expire automatically.
        with self._locks_guard:
            clip_lock = self._locks.setdefault(filename, Lock())
        with clip_lock:
            if not refresh and self._current(filename):
                return
            if not ffmpeg:
                raise AudioCacheError("生成 MP3 发音需要 FFmpeg，请安装后重试。", 503)
            try:
                self.folder.mkdir(parents=True, exist_ok=True)
            except OSError as error:
                raise AudioCacheError("无法创建本地发音缓存目录。", 507) from error
            data = _generate_clip(text, voice, ffmpeg, accent)
            try:
                if refresh:
                    updated = f"anki-tts-{hashlib.sha256(data).hexdigest()}.mp3"
                    _save(self.folder / updated, data)
                    _save(self.folder / (filename + ".current"), updated.encode("ascii"))
                else:
                    _save(self.folder / filename, data)
            except OSError as error:
                raise AudioCacheError("无法保存发音音频，请检查磁盘空间和读写权限。", 507) from error
