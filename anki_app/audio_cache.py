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
from .japanese_pitch import Accent, check_pitch, parse_accent
from .languages import Language
from .speech_quality import UnusableClip, read_pcm, speech_text, speech_window
from .voicevox import synthesize_headword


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


def _to_mp3(wav: bytes, ffmpeg: str, text: str, accent: Accent | None = None) -> bytes:
    """Convert synthesized WAV to widely supported Anki media."""
    start, end = speech_window(wav, text)
    if accent:
        check_pitch(*read_pcm(wav), accent)
    try:
        response = subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-i", "pipe:0",
             "-af", f"atrim=start={start:.3f}:end={end:.3f}",
             "-codec:a", "libmp3lame", "-b:a", "128k", "-f", "mp3", "pipe:1"],
            input=wav, capture_output=True, check=True, timeout=60,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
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


def narration_clip(text: str, language: Language, voice: Voice, ffmpeg: str) -> bytes:
    """Preserve paragraph pauses while using the card player's Japanese readings."""
    spoken = "\n".join(_spoken_text(line, "", language) for line in text.splitlines())
    return _generate_clip(spoken, voice, ffmpeg, None)


def _generate_voicevox(text: str, voice: Voice, ffmpeg: str, accent: Accent | None) -> bytes:
    try:
        return _to_mp3(synthesize_headword(text, voice, accent), ffmpeg, text)
    except UnusableClip as error:
        raise AudioCacheError(f"VOICEVOX 音频校验失败：{error}。请检查读音或更换音色。", 502) from error


def save_audio(path: Path, data: bytes) -> None:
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

    def _filename(
        self, text: str, language: Language, voice: Voice, accent: Accent | None, *,
        legacy: bool = False, voicevox: bool = False,
    ) -> str:
        version = "deepseek-mp3-v1" if legacy else "deepseek-mp3-v2"
        if voicevox:
            version = "voicevox-nemo-mp3-v1"
        key = [version, language, voice, text]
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

    def lookup_card(
        self, card: Card, voice: Voice, *, include_example: bool = True,
    ) -> tuple[dict[str, str | None], list[str]]:
        """Keep old recordings playable and exportable until their replacement succeeds."""
        status = {}
        legacy = []
        for kind, text in card_audio_texts(card, include_example=include_example).items():
            status[kind], missing = self._clip_status(card, kind, text, voice)
            if status[kind] and missing:
                legacy.append(kind)
        return status, legacy

    def _clip_status(self, card: Card, kind: str, text: str, voice: Voice) -> tuple[str | None, str | None]:
        if not text:
            return None, None
        is_voicevox = card.language == "ja" and kind == "entry"
        accent = parse_accent(text, card.pitch, for_synthesis=True) if is_voicevox else None
        filename = self._filename(text, card.language, voice, accent, voicevox=is_voicevox)
        current = self._current(filename)
        if current:
            return current, None
        old_accent = parse_accent(text, card.pitch) if is_voicevox else None
        if is_voicevox:
            old = self._current(self._filename(text, card.language, voice, old_accent))
            if old:
                return old, filename
        return self._current(self._filename(text, card.language, voice, old_accent, legacy=True)), filename

    def card_status(self, card: Card, voice: Voice, *, include_example: bool = True) -> dict[str, str | None]:
        return self.lookup_card(card, voice, include_example=include_example)[0]

    def inspect_cards(
        self, cards: list[Card], voice: Voice, *, include_example: bool = True,
    ) -> list[dict[str, object]]:
        """Report playable audio filenames and clips that still need generation."""
        items: list[dict[str, object]] = []
        for card in cards:
            audio: dict[str, str | None] = {}
            missing: list[str] = []
            keys: dict[str, str] = {}
            for kind, text in card_audio_texts(card, include_example=include_example).items():
                audio[kind], filename = self._clip_status(card, kind, text, voice)
                if filename:
                    missing.append(kind)
                    keys[kind] = filename
            items.append({"audio": audio, "missing": missing, "keys": keys})
        return items

    def generate_card(
        self, card: Card, voice: Voice, ffmpeg: str | None, *, include_example: bool = True,
        regenerate: str | None = None, part: str | None = None,
    ) -> dict[str, str | None]:
        if regenerate and part and regenerate != part:
            raise AudioCacheError("指定重录与发音片段参数不一致。", 400)
        target = regenerate or part
        texts = card_audio_texts(card, include_example=include_example)
        if not any(texts.values()) or (target and not texts.get(target)):
            raise AudioCacheError("请先填写需要朗读的词条或例句。", 400)
        for kind, text in texts.items():
            if text and (not target or target == kind):
                is_voicevox = card.language == "ja" and kind == "entry"
                accent = parse_accent(text, card.pitch, for_synthesis=True) if is_voicevox else None
                self._ensure(text, card.language, voice, ffmpeg, accent, refresh=bool(regenerate), voicevox=is_voicevox)
        return self.card_status(card, voice, include_example=include_example)

    def _ensure(
        self, text: str, language: Language, voice: Voice, ffmpeg: str | None, accent: Accent | None, *,
        refresh: bool, voicevox: bool,
    ) -> None:
        filename = self._filename(text, language, voice, accent, voicevox=voicevox)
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
            if voicevox:
                data = _generate_voicevox(text, voice, ffmpeg, accent)
            else:
                data = _generate_clip(text, voice, ffmpeg, accent)
            try:
                if refresh:
                    updated = f"anki-tts-{hashlib.sha256(data).hexdigest()}.mp3"
                    save_audio(self.folder / updated, data)
                    save_audio(self.folder / (filename + ".current"), updated.encode("ascii"))
                else:
                    save_audio(self.folder / filename, data)
            except OSError as error:
                raise AudioCacheError("无法保存发音音频，请检查磁盘空间和读写权限。", 507) from error
