"""FFmpeg / ffprobe media inspection, subtitle extraction, and WAV audio slicing."""

import json
import math
import os
import shutil
import subprocess
import wave
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from .languages import Language, matches_language


TEXT_SUBTITLES = {"subrip", "ass", "ssa", "mov_text", "webvtt", "text", "ttml", "sami", "microdvd"}
LOCAL_FORMATS = "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,mpeg,mpegts,flv,asf,ogg,aac,mp3,flac,wav"
UNKNOWN_LANGUAGES = {"", "und", "mul", "zxx"}
SAMPLE_RATE = 16_000
ASR_AUDIO_FILTER = "aresample=async=1:first_pts=0,highpass=f=100,lowpass=f=7500,dynaudnorm=f=150:g=15:m=6"
SUBTITLE_SHEET_FPS = 1.5
SUBTITLE_SHEET_ROWS = 15
SUBTITLE_CROP_RATIO = 0.28
BOTTOM_SUBTITLE_CROP_RATIO = 0.06
BOTTOM_SUBTITLE_SHEET_FPS = 2.0
BOTTOM_SUBTITLE_SHEET_ROWS = 20
_PROXY_ENV_KEYS = ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")


class MediaError(Exception):
    """Error raised when probing or extracting local media fails."""


@dataclass(frozen=True)
class Stream:
    """Metadata for a single subtitle or audio stream."""

    index: int
    language: str
    title: str
    default: bool

    def matches(self, language: Language) -> bool:
        return matches_language(self.language, language)


@dataclass(frozen=True)
class Video:
    """Probed subtitle tracks, primary audio track, and total duration."""

    subtitles: tuple[Stream, ...]
    audio: Stream | None
    duration: float
    has_video: bool = True


@dataclass(frozen=True)
class Window:
    """Frame-offset window for chunked ASR transcription."""

    start: int
    end: int

    @property
    def start_ms(self) -> int:
        return round(self.start * 1000 / SAMPLE_RATE)

    @property
    def end_ms(self) -> int:
        return round(self.end * 1000 / SAMPLE_RATE)


def _stream_priority(stream: Stream, language: Language = "en") -> tuple[bool, bool, int]:
    """Order selected-language tracks first, then default tracks, then lowest index."""
    return (not stream.matches(language), not stream.default, stream.index)


@dataclass(frozen=True)
class MediaTools:
    """Wrapper around local ffmpeg and ffprobe executables."""

    ffmpeg: str
    ffprobe: str

    @classmethod
    def discover(cls, project_dir: Path) -> "MediaTools | None":
        names = ("ffmpeg.exe", "ffprobe.exe") if os.name == "nt" else ("ffmpeg", "ffprobe")
        local = project_dir / ".tools" / "ffmpeg" / "bin"
        files = tuple(local / name for name in names)
        if all(path.is_file() for path in files):
            return cls(*(str(path) for path in files))
        ffmpeg, ffprobe = (shutil.which(name) for name in names)
        return cls(ffmpeg, ffprobe) if ffmpeg and ffprobe else None

    def probe(self, path: Path, *, require_video: bool = True, language: Language = "en") -> Video:
        """Inspect streams and duration of a local audio/video file."""
        result = self._run(
            self.ffprobe, "-v", "error", *self._input(path), "-show_streams", "-show_format",
            "-of", "json", error="无法读取视频，文件可能损坏或格式不受支持。", timeout=30,
        )
        try:
            info = json.loads(result)
            streams = info["streams"]
        except (KeyError, ValueError) as error:
            raise MediaError("无法解析视频的轨道信息。") from error
        has_video = any(
            s["codec_type"] == "video" and not s.get("disposition", {}).get("attached_pic") for s in streams
        )
        if require_video and not has_video:
            raise MediaError("此文件没有视频轨。请选择本地视频。")
        subtitles = [
            self._stream(s) for s in streams
            if s["codec_type"] == "subtitle" and s.get("codec_name") in TEXT_SUBTITLES
        ]
        audio = [self._stream(s) for s in streams if s["codec_type"] == "audio"]
        subtitles.sort(key=lambda stream: _stream_priority(stream, language))
        try:
            duration = float(info.get("format", {}).get("duration", 0))
        except (TypeError, ValueError):
            duration = 0.0
        return Video(
            tuple(subtitles),
            min(audio, key=lambda stream: _stream_priority(stream, language), default=None),
            duration,
            has_video=has_video,
        )

    @staticmethod
    def _stream(data: dict) -> Stream:
        tags = data.get("tags", {})
        return Stream(
            index=data["index"],
            language=tags.get("language", "").strip().lower().replace("_", "-"),
            title=tags.get("title", ""),
            default=bool(data.get("disposition", {}).get("default")),
        )

    def extract_subtitles(self, path: Path, stream: Stream) -> str:
        """Extract a text subtitle track as UTF-8 SRT."""
        result = self._run(
            self.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-copyts", "-start_at_zero",
            *self._input(path), "-map", f"0:{stream.index}", "-c:s", "srt", "-f", "srt", "pipe:1",
            error="无法提取该文本字幕轨。", timeout=60,
        )
        return result.decode("utf-8-sig", errors="replace")

    def extract_audio(
        self,
        path: Path,
        output: Path,
        stream: Stream,
        duration: float,
        *,
        start_seconds: float | None = None,
        end_seconds: float | None = None,
    ) -> None:
        """Decode an audio stream (or requested time slice) to mono 16 kHz PCM WAV for ASR."""
        trim_args: list[str] = []
        if start_seconds is not None and start_seconds > 0:
            trim_args.extend(("-ss", f"{start_seconds:.3f}"))
        if end_seconds is not None:
            trim_args.extend(("-to", f"{end_seconds:.3f}"))
        self._run(
            self.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", *self._input(path),
            "-map", f"0:{stream.index}", "-vn", "-sn", "-dn", "-ac", "1", "-ar", str(SAMPLE_RATE),
            "-af", ASR_AUDIO_FILTER, *trim_args, "-c:a", "pcm_s16le", str(output),
            error="无法从视频提取音频。", timeout=max(180, int(duration * 2)) if 0 < duration < 86_400 else 1800,
        )

    def extract_subtitle_sheets(
        self,
        source: Path | str,
        output_dir: Path,
        start_seconds: float,
        end_seconds: float,
        *,
        http_headers: dict[str, str] | None = None,
        direct_proxy: bool = False,
        fps: float = SUBTITLE_SHEET_FPS,
        rows: int = SUBTITLE_SHEET_ROWS,
        crop_ratio: float = SUBTITLE_CROP_RATIO,
    ) -> list[Path]:
        """Extract vertical contact sheets of the bottom subtitle band for a video range."""
        duration = end_seconds - start_seconds
        if duration <= 0.2:
            return []
        output_dir.mkdir(parents=True, exist_ok=True)
        for existing in output_dir.glob("sheet_*.jpg"):
            existing.unlink(missing_ok=True)
        frames = _sheet_frames(round(duration * 1000), fps)
        effective_rows = min(rows, frames)
        if not 0 < crop_ratio <= SUBTITLE_CROP_RATIO:
            raise ValueError("invalid subtitle crop ratio")
        crop_y = 1.0 - crop_ratio
        focused = crop_ratio == BOTTOM_SUBTITLE_CROP_RATIO
        scale = "scale='min(2*iw,2160)':-2:flags=lanczos," if focused else "scale='min(iw,1080)':-2,"
        vf = (
            # Pad the EOF by one sample interval, then keep exactly the planned frames.
            f"tpad=stop_mode=clone:stop_duration={1 / fps:.4f},"
            f"fps={fps:.4f},trim=end_frame={frames},"
            f"crop=iw:ih*{crop_ratio:.4f}:0:ih*{crop_y:.4f},"
            f"{scale}"
            "pad=iw:ih+4:0:0:color=black,"
            f"tile=1x{effective_rows}"
        )
        seek_args = ["-ss", f"{max(0.0, start_seconds):.3f}", "-t", f"{duration:.3f}"]
        env: dict[str, str] | None = None
        if isinstance(source, Path):
            input_args = [
                "-protocol_whitelist", "file,pipe",
                "-format_whitelist", LOCAL_FORMATS,
                *seek_args,
                "-i", str(source),
            ]
        else:
            header_lines: list[str] = []
            for key, value in (http_headers or {}).items():
                if not any(ch in key or ch in value for ch in ("\r", "\n")):
                    header_lines.append(f"{key}: {value}\r\n")
            input_args = []
            if header_lines:
                input_args.extend(("-headers", "".join(header_lines)))
            input_args.extend([*seek_args, "-i", source])
            if direct_proxy:
                env = {k: v for k, v in os.environ.items() if k not in _PROXY_ENV_KEYS}

        pattern = output_dir / "sheet_%03d.jpg"
        timeout = max(60, min(300, int(duration * 3)))
        self._run(
            self.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
            *input_args, "-an", "-sn", "-dn", "-vf", vf, "-q:v", "2" if focused else "3", str(pattern),
            error="无法截取视频画面用于硬字幕识别。", timeout=timeout, env=env,
        )
        return sorted(output_dir.glob("sheet_*.jpg"))

    @staticmethod
    def _input(path: Path) -> tuple[str, ...]:
        return ("-protocol_whitelist", "file,pipe", "-format_whitelist", LOCAL_FORMATS, "-i", str(path))

    @staticmethod
    def _run(
        executable: str,
        *args: str,
        error: str,
        timeout: int,
        env: dict[str, str] | None = None,
    ) -> bytes:
        try:
            return subprocess.run(
                [executable, *args], capture_output=True, timeout=timeout, check=True,
                env=env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ).stdout
        except subprocess.TimeoutExpired as cause:
            raise MediaError(f"{error} FFmpeg 处理超时。") from cause
        except subprocess.CalledProcessError as cause:
            raise MediaError(error) from cause
        except OSError as cause:
            raise MediaError("无法启动 FFmpeg 或 ffprobe，请检查本地工具安装。") from cause


def _sheet_frames(duration_ms: int, fps: float) -> int:
    return max(1, math.floor(duration_ms * fps / 1000 + 0.5))


def timed_sheets(
    paths: list[Path], start_ms: int, end_ms: int,
    *, fps: float = SUBTITLE_SHEET_FPS, rows: int = SUBTITLE_SHEET_ROWS,
) -> Iterator[tuple[int, int, Path | None]]:
    """Yield intervals even when an intermediate contact sheet is absent."""
    images = {path.name: path for path in paths}
    frames = _sheet_frames(end_ms - start_ms, fps)
    count = math.ceil(frames / rows)
    step = round(1000 * rows / fps)
    for index in range(count):
        start = start_ms + index * step
        end = end_ms if index == count - 1 else start + step
        yield start, end, images.get(f"sheet_{index + 1:03d}.jpg")


def write_audio_window(source: wave.Wave_read, output: Path, window: Window) -> None:
    """Write a single audio Window slice from an open WAV reader to output."""
    source.setpos(window.start)
    with wave.open(str(output), "wb") as target:
        target.setparams(source.getparams())
        target.writeframes(source.readframes(window.end - window.start))
