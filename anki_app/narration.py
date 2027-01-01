"""On-demand, resumable MP3 narration for a saved reading document."""

import hashlib
import logging
import re
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path
from threading import Lock
from typing import get_args

from .audio_cache import AudioCacheError, narration_clip, save_audio
from .deepseek import Voice
from .furigana import ruby_parts
from .languages import Language
from .markdown_source import MARKDOWN, sentence_boundaries
from .speech_quality import speech_text
from .subtitle_library import LibraryConflict, LibraryUnavailable, SubtitleLibrary


def _split(text: str, language: Language):
    limit = 80 if language == "ja" else 220
    start = previous = 0
    boundaries = set(sentence_boundaries(text, language))
    boundaries.update(match.end() for match in re.finditer("\n", text))
    for end in sorted(boundaries):
        if end - start <= limit:
            previous = end
            continue
        # Finish at the previous sentence where possible, then split oversized
        # sentences at a clause or word boundary before resorting to a hard cut.
        if previous > start:
            yield text[start:previous].strip()
            start = previous
        while end - start > limit:
            window = text[start:start + limit]
            breaks = [m.end() for m in re.finditer(r"[、，,;；:：]\s*|\s+", window)]
            cut = breaks[-1] if breaks and breaks[-1] >= limit // 3 else limit
            yield window[:cut].strip()
            start += cut
        previous = end
    yield text[start:].strip()


@lru_cache(maxsize=4)
def narration_plan(markdown: str, language: Language) -> tuple[str, tuple[str, ...]]:
    paragraphs = []
    for token in MARKDOWN.parse(markdown):
        if token.type != "inline":
            continue
        text = "".join(
            " " if child.type in ("softbreak", "hardbreak") else child.content
            for child in token.children or ()
            if child.type in ("text", "code_inline", "softbreak", "hardbreak")
        )
        if language == "ja":
            text = "".join(reading or base for base, reading in ruby_parts(text))
        if cleaned := speech_text(text):
            paragraphs.append(cleaned)
    text = "\n".join(paragraphs)
    chunks = tuple(piece for piece in _split(text, language) if any(c.isalnum() for c in piece))
    version = hashlib.sha256(("\0".join(("v1", language, *chunks))).encode()).hexdigest()[:32]
    return version, chunks


def _assemble(folder: Path, total: int, ffmpeg: str) -> None:
    target = folder / "reading.mp3"
    if total == 1:
        (folder / "0.mp3").replace(target)
        return
    # Remux in reading order, with a single seek index and no lossy re-encoding.
    manifest = folder / "parts.txt"
    temporary = folder / "joined.mp3"
    try:
        manifest.write_text("".join(f"file '{i}.mp3'\n" for i in range(total)), encoding="ascii")
        subprocess.run(
            [ffmpeg, "-v", "error", "-nostdin", "-y", "-f", "concat", "-i", manifest.name,
             "-c:a", "copy", temporary.name],
            cwd=folder, capture_output=True, check=True, timeout=120,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if not temporary.stat().st_size:
            raise AudioCacheError("未生成有效的朗读音频，请重试。")
        temporary.replace(target)
    except subprocess.SubprocessError as error:
        raise AudioCacheError("无法合并朗读音频，请检查 FFmpeg 后重试。") from error
    finally:
        manifest.unlink(missing_ok=True)
        temporary.unlink(missing_ok=True)
    for i in range(total):
        (folder / f"{i}.mp3").unlink(missing_ok=True)


def _root(library: SubtitleLibrary, identifier: str) -> Path:
    key = hashlib.sha256(identifier.encode()).hexdigest()[:32]
    return library.path.parent / "narrations" / key


_files = Lock()
_recording: set[Path] = set()


def prune_narrations(library: SubtitleLibrary, identifier: str) -> None:
    """Discard obsolete takes after saving, appending to or deleting a document."""
    root = _root(library, identifier)
    if not root.is_dir():
        return
    try:
        with _files:
            try:
                reading, language, _, _ = library.reading_snapshot(identifier)
            except KeyError:
                shutil.rmtree(root)
                return
            version, _ = narration_plan(reading, language)
            for folder in root.iterdir():
                if folder.is_dir() and folder.name != version:
                    shutil.rmtree(folder)
    except (OSError, LibraryUnavailable):
        logging.exception("Could not clean up obsolete narration files")


class Narration:
    def __init__(self, library: SubtitleLibrary, identifier: str, expected_saved_at: str | None = None):
        self.library = library
        self.identifier = identifier
        reading, self.language, _, saved_at = library.reading_snapshot(identifier)
        if expected_saved_at is not None and saved_at != expected_saved_at:
            raise LibraryConflict("语料文档已更新，请刷新后重试。")
        self.version, self.parts = narration_plan(reading, self.language)
        self.folder = _root(library, identifier) / self.version

    def _progress(self, voice: Voice) -> dict:
        folder = self.folder / voice
        ready = (folder / "reading.mp3").is_file()
        completed = 0
        if ready:
            completed = len(self.parts)
        elif folder.is_dir():
            names = {path.name for path in folder.iterdir()}
            while f"{completed}.mp3" in names:
                completed += 1
        return {"ready": ready, "completed": completed}

    def status(self) -> dict:
        with _files:
            return {
                "version": self.version, "total": len(self.parts),
                "voices": {voice: self._progress(voice) for voice in get_args(Voice)},
            }

    def delete(self, voice: Voice) -> None:
        folder = self.folder / voice
        with _files:
            if folder in _recording:
                raise LibraryConflict("当前片段仍在生成，请稍后再删除。")
            if folder.is_dir():
                shutil.rmtree(folder)
                for parent in (self.folder, self.folder.parent):
                    if not any(parent.iterdir()):
                        parent.rmdir()

    def generate(self, voice: Voice, index: int, ffmpeg: str | None) -> None:
        """Process at most one segment per request. Retries never bill a saved segment twice."""
        folder = self.folder / voice
        with _files:
            if not self.parts:
                raise AudioCacheError("阅读版中没有可朗读的正文。", 400)
            progress = self._progress(voice)
            if progress["ready"] or index < progress["completed"]:
                return
            if folder in _recording or index != progress["completed"]:
                raise LibraryConflict("朗读进度已变化或其他页面正在生成，请刷新后重试。")
            if not ffmpeg:
                raise AudioCacheError("生成朗读音频需要 FFmpeg，请安装后重试。", 503)
            _recording.add(folder)
        try:
            clip = None
            if index < len(self.parts):
                clip = narration_clip(self.parts[index], self.language, voice, ffmpeg)
            with _files:
                # The network call runs outside the lock. Never republish an obsolete take.
                reading, language, _, _ = self.library.reading_snapshot(self.identifier)
                version, _ = narration_plan(reading, language)
                if version != self.version:
                    raise LibraryConflict("生成期间正文已更新，请刷新后重新生成。")
                if clip is not None:
                    folder.mkdir(parents=True, exist_ok=True)
                    save_audio(folder / f"{index}.mp3", clip)
                if index + 1 >= len(self.parts):
                    _assemble(folder, len(self.parts), ffmpeg)
        finally:
            with _files:
                _recording.discard(folder)
