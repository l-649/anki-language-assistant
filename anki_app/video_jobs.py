"""In-process background job manager for local and Bilibili video-to-Markdown pipelines."""

import logging
import shutil
import time
import wave
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock, RLock
from typing import BinaryIO
from uuid import uuid4

from .bilibili import BilibiliError, is_bilibili_direct_proxy, open_bilibili
from .deepseek import ASR_KEY_MISSING, SpeechError, api_key, transcribe_audio
from .image_ocr import (
    ImageOCRError, extract_video_subtitle_lines, inspect_video_subtitle_layout, merge_subtitle_ocr_lines,
)
from .languages import Language, MATERIAL_LABELS
from .subtitle_timeline import (
    Segment,
    Transcript,
    assemble,
    assess_speech,
    plan_audio,
    screen_matches_speech,
    select_transcript,
)
from .utils import safe_stem, sanitize_filename
from .video_markdown import (
    Cue,
    filter_cues_by_time,
    format_time_range,
    format_time_seconds,
    parse_srt,
    parse_time_range,
    render_documents,
)
from .video_media import (
    BOTTOM_SUBTITLE_CROP_RATIO,
    BOTTOM_SUBTITLE_SHEET_FPS,
    BOTTOM_SUBTITLE_SHEET_ROWS,
    SAMPLE_RATE,
    SUBTITLE_CROP_RATIO,
    UNKNOWN_LANGUAGES,
    MediaError,
    MediaTools,
    Stream,
    Video,
    Window,
    timed_sheets,
    write_audio_window,
)


LOGGER = logging.getLogger(__name__)
TOOLS_MISSING = "找不到 ffmpeg 和 ffprobe。请按说明安装 FFmpeg 后重试。"
JOB_LIFETIME = 24 * 60 * 60
SEGMENT_WORKERS = 2
ASR_RECHECK_INTERVAL = 5
HARD_SUBTITLE_PROBE_LIMIT = 2
HARD_SUBTITLE_MIN_SPEECH_SECONDS = 3.0
SCREEN_EMPTY_FALLBACK_STREAK = 2
ACTIVE_STATES = {
    "queued", "probing", "subtitles", "audio", "transcribing", "remote_metadata", "remote_audio",
}


class JobConflict(Exception):
    """Raised when a requested job transition is invalid in the job's current state."""


class _PauseRequested(Exception):
    """Unwind the worker at a checkpoint after retaining completed work."""


@dataclass
class VideoJob:
    """State container for a single local or remote video processing task."""

    id: str
    title: str
    folder: TemporaryDirectory
    tools: MediaTools
    url: str | None = None
    language: Language = "en"
    start_seconds: float | None = None
    end_seconds: float | None = None
    state: str = "queued"
    message: str = "任务已排队。"
    updated: float = field(default_factory=time.monotonic)
    media: Video | None = None
    downloaded_media: Path | None = None
    video_stream_url: str | None = None
    video_stream_path: Path | None = None
    screen_cache_attempted: bool = False
    video_stream_headers: dict[str, str] = field(default_factory=dict)
    choices: tuple[tuple[Stream, str], ...] = ()
    selection: Stream | None = None
    use_audio: bool = False
    plan: list[Segment] = field(default_factory=list)
    segments: dict[int, list[Transcript]] = field(default_factory=dict)
    force_audio: bool = False
    screen_crop_ratio: float | None = None
    hard_subtitles: bool | None = None
    hard_subtitle_probes: int = 0
    screen_empty_streak: int = 0
    screen_lock: RLock = field(default_factory=RLock, repr=False)
    retryable: bool = False
    pause_requested: bool = False
    paused_stage: str | None = None
    future: Future | None = field(default=None, repr=False)
    source: str | None = None
    notice: str | None = None
    documents: dict[str, str] | None = None

    @property
    def path(self) -> Path:
        return Path(self.folder.name)


class VideoJobs:
    """Thread-safe queue and lifecycle manager for video transcription jobs."""

    def __init__(self, project_dir: Path) -> None:
        self.project_dir = project_dir
        self.tools = MediaTools.discover(project_dir)
        self._jobs: dict[str, VideoJob] = {}
        self._lock = Lock()
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="video")

    def media_tools(self) -> MediaTools | None:
        if self.tools is None:
            self.tools = MediaTools.discover(self.project_dir)
        return self.tools

    def shutdown(self) -> None:
        """Stop the background worker and clean up all temporary job directories."""
        self._worker.shutdown(wait=False, cancel_futures=True)
        with self._lock:
            for job in self._jobs.values():
                job.folder.cleanup()
            self._jobs.clear()

    def create(
        self,
        filename: str,
        file: BinaryIO,
        tools: MediaTools,
        *,
        language: Language = "en",
        start_seconds: float | int | str | None = None,
        end_seconds: float | int | str | None = None,
    ) -> dict:
        """Stage an uploaded local video file and enqueue it for processing."""
        parsed_start, parsed_end = parse_time_range(start_seconds, end_seconds)
        title = safe_stem(filename, default="视频字幕", max_length=120)
        job = self._new_job(title, tools, language, parsed_start, parsed_end)
        try:
            target_path = job.path / "source"
            with target_path.open("wb") as target:
                shutil.copyfileobj(file, target, length=1024 * 1024)
            if target_path.stat().st_size == 0:
                raise ValueError("请选择一个非空视频文件。")
        except BaseException:
            job.folder.cleanup()
            raise
        return self._register(job)

    def create_bilibili(
        self,
        url: str,
        tools: MediaTools,
        *,
        language: Language = "en",
        start_seconds: float | int | str | None = None,
        end_seconds: float | int | str | None = None,
    ) -> dict:
        """Create and enqueue a Bilibili video processing job."""
        parsed_start, parsed_end = parse_time_range(start_seconds, end_seconds)
        job = self._new_job("Bilibili 视频", tools, language, parsed_start, parsed_end)
        job.url = url
        return self._register(job)

    @staticmethod
    def _safe_title(title: str) -> str:
        return sanitize_filename(title, default="视频字幕", max_length=120)

    @staticmethod
    def _new_job(
        title: str,
        tools: MediaTools,
        language: Language = "en",
        start_seconds: float | None = None,
        end_seconds: float | None = None,
    ) -> VideoJob:
        identifier = uuid4().hex
        folder = TemporaryDirectory(prefix=f"anki-video-{identifier}-", ignore_cleanup_errors=True)
        return VideoJob(
            identifier,
            title,
            folder,
            tools,
            language=language,
            start_seconds=start_seconds,
            end_seconds=end_seconds,
        )

    def _register(self, job: VideoJob) -> dict:
        with self._lock:
            self._prune()
            self._jobs[job.id] = job
            return self._enqueue(job)

    def status(self, identifier: str) -> dict:
        with self._lock:
            return self._snapshot(self._lookup(identifier))

    def select(self, identifier: str, stream_index: int | None) -> dict:
        with self._lock:
            job = self._lookup(identifier)
            if job.state != "selecting":
                raise JobConflict("当前任务无需选择字幕轨。")
            chosen = next((stream for stream, _ in job.choices if stream.index == stream_index), None)
            if stream_index is not None and chosen is None:
                raise JobConflict("请选择此视频中列出的字幕轨。")
            if stream_index is None and not (job.media and job.media.audio):
                raise JobConflict("此视频没有可用于转写的音轨。")
            job.selection = chosen
            job.use_audio = stream_index is None
            job.force_audio = job.use_audio
            job.choices = ()
            return self._enqueue(job)

    def retry(self, identifier: str) -> dict:
        with self._lock:
            job = self._lookup(identifier)
            if job.state != "failed" or not job.retryable:
                raise JobConflict("当前任务无法重试。")
            return self._enqueue(job)

    def pause(self, identifier: str) -> dict:
        with self._lock:
            job = self._lookup(identifier)
            if job.state in {"pausing", "paused"}:
                return self._snapshot(job)
            if job.state not in ACTIVE_STATES:
                raise JobConflict("当前任务无法暂停。")
            job.paused_stage = job.state
            job.updated = time.monotonic()
            if job.future is not None and job.future.cancel():
                job.state, job.message = "paused", "已暂停提取，当前进度已保留。请保持应用运行，点击继续提取可恢复任务。"
            else:
                job.pause_requested = True
                job.state, job.message = "pausing", "正在暂停，当前处理步骤完成后将停止。"
            return self._snapshot(job)

    def resume(self, identifier: str) -> dict:
        with self._lock:
            job = self._lookup(identifier)
            if job.state != "paused":
                raise JobConflict("任务暂停后才能继续提取。")
            return self._enqueue(job)

    def download(self, identifier: str, version: str) -> tuple[str, str]:
        with self._lock:
            job = self._lookup(identifier)
            if job.documents is None:
                raise JobConflict("转录完成后即可下载。")
            return job.title, job.documents[version]

    def _lookup(self, identifier: str) -> VideoJob:
        self._prune()
        return self._jobs[identifier]

    def _prune(self) -> None:
        cutoff = time.monotonic() - JOB_LIFETIME
        for identifier, job in list(self._jobs.items()):
            if job.state in {"ready", "failed", "selecting", "paused"} and job.updated < cutoff:
                job.folder.cleanup()
                del self._jobs[identifier]

    @staticmethod
    def _snapshot(job: VideoJob) -> dict:
        return {
            "id": job.id,
            "title": job.title,
            "language": job.language,
            "start_seconds": job.start_seconds,
            "end_seconds": job.end_seconds,
            "time_range": format_time_range(job.start_seconds, job.end_seconds),
            "state": job.state,
            "paused_stage": job.paused_stage,
            "message": job.message,
            "completed": len(job.segments),
            "total": len(job.plan),
            "retryable": job.retryable,
            "tracks": [
                {"index": track.index, "title": track.title, "sample": sample}
                for track, sample in job.choices
            ],
            "can_transcribe": bool(job.media and job.media.audio),
            "source": job.source,
            "url": job.url,
            "notice": job.notice,
            "documents": job.documents,
        }

    def _enqueue(self, job: VideoJob) -> dict:
        job.state, job.message = "queued", "任务已排队。"
        job.updated, job.retryable = time.monotonic(), False
        job.pause_requested = False
        job.paused_stage = None
        job.future = self._worker.submit(self._process, job)
        return self._snapshot(job)

    def _checkpoint(self, job: VideoJob) -> None:
        with self._lock:
            if job.pause_requested:
                raise _PauseRequested()

    def _update(self, job: VideoJob, state: str, message: str, **changes) -> None:
        with self._lock:
            # Save any completed phase (such as downloaded audio) before pausing.
            for name, value in changes.items():
                setattr(job, name, value)
            if state in ACTIVE_STATES and job.pause_requested:
                raise _PauseRequested()
            job.state, job.message, job.updated = state, message, time.monotonic()
            if state not in ACTIVE_STATES:
                job.pause_requested = False
                if state != "paused":
                    job.paused_stage = None

    def _process(self, job: VideoJob) -> None:
        try:
            self._checkpoint(job)
            self._run(job)
        except _PauseRequested:
            self._update(job, "paused", "已暂停提取，当前进度已保留。请保持应用运行，点击继续提取可恢复任务。")
        except (SpeechError, BilibiliError) as error:
            self._fail(job, str(error), error.retryable)
        except (MediaError, wave.Error, EOFError, OSError) as error:
            self._fail(job, str(error) if isinstance(error, MediaError) else "无法处理本地音视频文件，请检查文件和磁盘空间。")
        except Exception:
            LOGGER.exception("Video job failed: %s", job.id)
            self._fail(job, "视频处理失败，请重新上传视频。")

    def _fail(self, job: VideoJob, message: str, retryable: bool = False) -> None:
        if not retryable:
            job.folder.cleanup()
        self._update(job, "failed", message, retryable=retryable)

    def _run(self, job: VideoJob) -> None:
        if job.url is not None:
            self._run_bilibili(job, job.url)
            return

        source = job.path / "source"
        media = job.media
        if media is None:
            self._update(job, "probing", "正在检测音轨和字幕。")
            media = job.tools.probe(source, **({"language": job.language} if job.language != "en" else {}))
            self._update(job, "probing", "已检测视频轨道。", media=media)

        if not job.use_audio:
            self._update(job, "subtitles", "正在提取文本字幕。")
            tracks = (job.selection,) if job.selection else tuple(s for s in media.subtitles if s.matches(job.language))
            had_subtitles = False
            for track in tracks:
                self._checkpoint(job)
                raw_cues = self._read_subtitles(job, source, track)
                if raw_cues:
                    had_subtitles = True
                    cues = filter_cues_by_time(raw_cues, job.start_seconds, job.end_seconds)
                    if cues:
                        self._complete(job, cues, source="subtitles")
                        return
            if had_subtitles and self._has_time_range(job):
                range_label = format_time_range(job.start_seconds, job.end_seconds)
                raise MediaError(f"指定时间段（{range_label}）内没有找到字幕，请检查时间范围。")
            if job.selection is None:
                choices = []
                had_unlabelled = False
                for track in media.subtitles:
                    if track.language in UNKNOWN_LANGUAGES:
                        self._checkpoint(job)
                        raw_cues = self._read_subtitles(job, source, track)
                        if raw_cues:
                            had_unlabelled = True
                            cues = filter_cues_by_time(raw_cues, job.start_seconds, job.end_seconds)
                            if cues:
                                sample = " ".join(cue.text for cue in cues[:2])
                                choices.append((track, sample[:240]))
                if choices:
                    self._update(job, "selecting", f"发现未标记语言的文本字幕，请确认{MATERIAL_LABELS[job.language]}字幕轨。", choices=tuple(choices))
                    return
                if had_unlabelled and self._has_time_range(job) and not media.audio:
                    range_label = format_time_range(job.start_seconds, job.end_seconds)
                    raise MediaError(f"指定时间段（{range_label}）内没有找到字幕，请检查时间范围。")
            with self._lock:
                job.use_audio = True

        if not media.audio:
            raise MediaError(f"视频没有可用的{MATERIAL_LABELS[job.language]}文本字幕，也没有可用于转写的音轨。")
        if not api_key():
            raise SpeechError(ASR_KEY_MISSING)
        self._transcribe(job, source, media)

    def _run_bilibili(self, job: VideoJob, url: str) -> None:
        media, source = job.media, job.downloaded_media
        if media is None or source is None:
            self._update(job, "remote_metadata", "正在读取 Bilibili 视频信息。", notice=None)
            with open_bilibili(url, job.path, job.tools.ffmpeg) as video:
                material = MATERIAL_LABELS[job.language]
                self._update(job, "subtitles", f"正在查找 Bilibili {material}字幕。", title=self._safe_title(video.title))
                raw_cues = video.english_subtitles() if job.language == "en" else video.subtitles_for(job.language)
                if raw_cues:
                    cues = filter_cues_by_time(raw_cues, job.start_seconds, job.end_seconds)
                    if not cues:
                        range_label = format_time_range(job.start_seconds, job.end_seconds)
                        raise BilibiliError(f"指定时间段（{range_label}）内没有找到字幕，请检查时间范围。")
                    self._complete(job, cues, source="bilibili_subtitles")
                    return
                if not video.has_audio:
                    reason = video.unavailable_subtitles or f"没有可访问的{material}字幕。"
                    raise BilibiliError(f"{reason} 此视频也没有可获取的公开音轨。")
                video_duration = getattr(video, "duration", 0.0)
                if (
                    isinstance(video_duration, (int, float))
                    and video_duration > 0
                    and job.start_seconds is not None
                    and job.start_seconds >= video_duration
                ):
                    raise BilibiliError(
                        f"开始时间（{format_time_seconds(job.start_seconds)}）超过了视频总时长（{format_time_seconds(video_duration)}）。"
                    )
                self._update(
                    job, "remote_audio", "正在获取 Bilibili 音轨。", notice=video.unavailable_subtitles,
                )
                if not api_key():
                    raise SpeechError(ASR_KEY_MISSING)
                stream_source = video.video_stream_source() if hasattr(video, "video_stream_source") else None
                video_stream_url: str | None = None
                video_stream_headers: dict[str, str] = {}
                if (
                    isinstance(stream_source, tuple)
                    and len(stream_source) == 2
                    and isinstance(stream_source[0], str)
                ):
                    video_stream_url = stream_source[0]
                    video_stream_headers = dict(stream_source[1] or {})
                source = video.download_audio()
            media = job.tools.probe(source, require_video=False, **({"language": job.language} if job.language != "en" else {}))
            if not media.audio:
                raise BilibiliError("Bilibili 提供的媒体中没有可转写的音轨。")
            self._update(
                job,
                "audio",
                "已获取 Bilibili 音轨。",
                media=media,
                downloaded_media=source,
                video_stream_url=video_stream_url,
                video_stream_headers=video_stream_headers,
            )
        self._transcribe(job, source, media)

    @staticmethod
    def _read_subtitles(job: VideoJob, source: Path, track: Stream) -> list[Cue]:
        try:
            return parse_srt(job.tools.extract_subtitles(source, track), job.language)
        except MediaError:
            return []

    @staticmethod
    def _has_time_range(job: VideoJob) -> bool:
        return job.start_seconds is not None or job.end_seconds is not None

    def _read_screen(self, job: VideoJob, source: Path, media: Video, cue: Cue, directory: Path) -> list[Transcript] | None:
        def read():
            cached_path = job.video_stream_path
            result = self._capture_screen(job, source, media, cue, directory)
            if result is None and job.url and job.video_stream_url and cached_path is None:
                with job.screen_lock:
                    self._cache_remote_screen(job)
                    if job.video_stream_path:
                        result = self._capture_screen(job, source, media, cue, directory)
            return result

        # Only one worker may discover the subtitle layout or cache a failed CDN seek.
        if job.screen_crop_ratio is None:
            with job.screen_lock:
                return read()
        return read()

    @staticmethod
    def _capture_screen(job: VideoJob, source: Path, media: Video, cue: Cue, directory: Path) -> list[Transcript] | None:
        if job.url is not None:
            video_source = job.video_stream_path or job.video_stream_url
            if not video_source:
                return []
        elif media.has_video:
            video_source = source
        else:
            return []
        def capture(output: Path, crop_ratio: float) -> list[Path] | None:
            options = {}
            if crop_ratio == BOTTOM_SUBTITLE_CROP_RATIO:
                options = {
                    "crop_ratio": crop_ratio,
                    "fps": BOTTOM_SUBTITLE_SHEET_FPS,
                    "rows": BOTTOM_SUBTITLE_SHEET_ROWS,
                }
            try:
                return job.tools.extract_subtitle_sheets(
                    video_source, output, cue.start_ms / 1000, cue.end_ms / 1000,
                    http_headers=job.video_stream_headers or None,
                    direct_proxy=bool(job.url and is_bilibili_direct_proxy()),
                    **options,
                )
            except (MediaError, OSError) as error:
                LOGGER.warning("Subtitle capture failed at %d ms: %s", cue.start_ms, error)
                return None

        def read_sheets(
            sheets: list[Path], *, focused: bool, inspect_layout: bool = False,
        ) -> tuple[list[Transcript], list[bool]]:
            results = []
            layout_votes = []
            timing = {"fps": BOTTOM_SUBTITLE_SHEET_FPS, "rows": BOTTOM_SUBTITLE_SHEET_ROWS} if focused else {}
            for start, end, sheet in timed_sheets(sheets, cue.start_ms, cue.end_ms, **timing):
                text = ""
                if sheet:
                    try:
                        data = sheet.read_bytes()
                        if inspect_layout:
                            sample = inspect_video_subtitle_layout(data, job.language)
                            lines = sample.lines
                            if lines:
                                layout_votes.append(sample.bottom_line)
                        else:
                            lines = extract_video_subtitle_lines(data, job.language, focused=focused)
                        text = merge_subtitle_ocr_lines([lines], job.language)
                    except (ImageOCRError, OSError) as error:
                        LOGGER.warning("Screen subtitle OCR failed at %d ms: %s", start, error)
                interval = Cue(start, end, text)
                results.append(Transcript(interval, "screen" if text else "missing"))
            return results, layout_votes

        crop_ratio = job.screen_crop_ratio or SUBTITLE_CROP_RATIO
        focused = crop_ratio == BOTTOM_SUBTITLE_CROP_RATIO
        sheets = capture(directory, crop_ratio)
        if sheets is None or not sheets:
            return sheets
        inspect_layout = job.screen_crop_ratio is None
        results, layout_votes = read_sheets(sheets, focused=focused, inspect_layout=inspect_layout)
        if inspect_layout and layout_votes and all(layout_votes):
            # Verify the proposed crop against the visible dialogue in the full sheet
            # before applying the narrower region to the rest of the video.
            focused_sheets = capture(directory / "focused", BOTTOM_SUBTITLE_CROP_RATIO)
            if focused_sheets:
                focused_results, _ = read_sheets(focused_sheets, focused=True)
                broad_text = "".join(c for item in results for c in item.cue.text if c.isalnum())
                narrow_text = "".join(c for item in focused_results for c in item.cue.text if c.isalnum())
                agreement = SequenceMatcher(None, broad_text, narrow_text, autojunk=False).ratio()
                if narrow_text and len(narrow_text) >= len(broad_text) * 0.7 and agreement >= 0.65:
                    job.screen_crop_ratio = BOTTOM_SUBTITLE_CROP_RATIO
                    return focused_results
        if focused and not any(item.cue.text for item in results):
            # A scene or subtitle layout may change later in the same video.
            broad_sheets = capture(directory / "broad", SUBTITLE_CROP_RATIO)
            if broad_sheets:
                broad_results, _ = read_sheets(broad_sheets, focused=False)
                if any(item.cue.text for item in broad_results):
                    with job.screen_lock:
                        job.screen_crop_ratio = SUBTITLE_CROP_RATIO
                    return broad_results
        if inspect_layout and layout_votes:
            job.screen_crop_ratio = SUBTITLE_CROP_RATIO
        return results

    @staticmethod
    def _segment_cue(job: VideoJob, segment: Segment) -> Cue:
        offset = round((job.start_seconds or 0.0) * 1000)
        return Cue(offset + segment.span.start_ms, offset + segment.span.end_ms, "")

    def _cache_remote_screen(self, job: VideoJob) -> None:
        """Cache the video once if seeking fails or many frames will be needed."""
        if not job.url or job.video_stream_path or job.screen_cache_attempted:
            return
        job.screen_cache_attempted = True
        try:
            with open_bilibili(job.url, job.path, job.tools.ffmpeg) as video:
                refreshed = video.video_stream_source()
                if refreshed:
                    job.video_stream_url, job.video_stream_headers = refreshed
                path = video.download_video()
            if not job.tools.probe(path, require_video=False).has_video:
                raise MediaError("Bilibili 缓存文件中没有视频轨。")
            job.video_stream_path = path
        except (BilibiliError, MediaError) as error:
            LOGGER.warning("Screen video cache unavailable; using remote stream: %s", error)

    @staticmethod
    def _speech_for_segment(job: VideoJob, audio: Path, segment: Segment, directory: Path) -> Transcript:
        offset = round((job.start_seconds or 0.0) * 1000)
        text = ""
        if not segment.silent:
            clip = directory / "audio.wav"
            with wave.open(str(audio), "rb") as stream:
                write_audio_window(stream, clip, segment.audio)
            text = transcribe_audio(clip)
        return assess_speech(text, segment, offset, job.language)

    def _fill_screen_gaps(
        self, job: VideoJob, audio: Path, segment: Segment, screen: list[Transcript], directory: Path,
    ) -> list[Transcript]:
        """Use audio only for intervals without readable captions."""
        offset = round((job.start_seconds or 0.0) * 1000)
        results = []
        for item in screen:
            if item.source == "screen" or segment.silent:
                results.append(item)
                continue
            start = max(segment.span.start, round((item.cue.start_ms - offset) * SAMPLE_RATE / 1000))
            end = min(segment.span.end, round((item.cue.end_ms - offset) * SAMPLE_RATE / 1000))
            if end <= start:
                results.append(item)
                continue
            span = Window(start, end)
            ratio = (end - start) / (segment.span.end - segment.span.start)
            gap = Segment(span, span, segment.speech_seconds * ratio, False)
            speech = self._speech_for_segment(job, audio, gap, directory)
            # Preserve the original sheet interval (rounded to milliseconds).
            cue = Cue(item.cue.start_ms, item.cue.end_ms, speech.cue.text)
            results.append(Transcript(cue, speech.source, speech.uncertain))
        return results

    @staticmethod
    def _has_visual_source(job: VideoJob, media: Video) -> bool:
        if job.url is not None:
            return bool(job.video_stream_path or job.video_stream_url)
        return media.has_video

    def _recognize(
        self, job: VideoJob, source: Path, media: Video, audio: Path, index: int, prefer_screen: bool,
    ) -> list[Transcript]:
        segment = job.plan[index]
        with TemporaryDirectory(dir=job.path, prefix=f"segment_{index}_") as scratch:
            directory = Path(scratch)
            screen = None
            if prefer_screen:
                if job.url and job.plan[-1].span.end_ms >= 120_000:
                    with job.screen_lock:
                        self._cache_remote_screen(job)
                screen = self._read_screen(job, source, media, self._segment_cue(job, segment), directory)
                has_screen_text = bool(screen) and any(item.source == "screen" for item in screen)
                if has_screen_text:
                    with job.screen_lock:
                        job.screen_empty_streak = 0
                if self._reliable_screen(job, segment, screen):
                    return screen
                if job.hard_subtitles is True and has_screen_text and screen is not None:
                    if any(item.source == "missing" for item in screen):
                        return self._fill_screen_gaps(job, audio, segment, screen, directory)
                    return screen

            speech = self._speech_for_segment(job, audio, segment, directory)
            if prefer_screen and job.hard_subtitles is True and not any(
                item.source == "screen" for item in (screen or [])
            ):
                if speech.source == "speech" and not speech.uncertain:
                    with job.screen_lock:
                        job.screen_empty_streak += 1
                        if job.screen_empty_streak >= SCREEN_EMPTY_FALLBACK_STREAK:
                            job.hard_subtitles = False
                    return [speech]

            should_probe = (
                not job.force_audio
                and job.hard_subtitles is None
                and self._has_visual_source(job, media)
                and not segment.silent
                and segment.speech_seconds >= HARD_SUBTITLE_MIN_SPEECH_SECONDS
                and not (index > 0 and index % ASR_RECHECK_INTERVAL == 0)
            )
            use_hard_subtitles = (
                not job.force_audio
                and job.hard_subtitles is True
                and self._has_visual_source(job, media)
                and not segment.silent
            )
            if speech.source == "speech" and not speech.uncertain and not should_probe and not use_hard_subtitles:
                return [speech]
            if screen is None:
                screen = self._read_screen(job, source, media, speech.cue, directory)

            matched_screen = bool(screen) and screen_matches_speech(speech, screen, job.language)
            if matched_screen:
                with job.screen_lock:
                    job.hard_subtitles = True
                    job.screen_empty_streak = 0
            elif should_probe and speech.source == "speech" and not speech.uncertain:
                with job.screen_lock:
                    if job.hard_subtitles is None:
                        job.hard_subtitle_probes += 1
                        if job.hard_subtitle_probes >= HARD_SUBTITLE_PROBE_LIMIT:
                            job.hard_subtitles = False

            if use_hard_subtitles and screen and any(item.source == "screen" for item in screen):
                if any(item.source == "missing" for item in screen):
                    return self._fill_screen_gaps(job, audio, segment, screen, directory)
                return screen

            result = select_transcript(
                speech, screen or [], job.language, prefer_matching_screen=matched_screen,
            )
            has_screen = any(item.source == "screen" for item in result)
            has_gap = any(item.source == "missing" for item in result)
            if has_screen and has_gap and (prefer_screen or speech.source == "speech"):
                return self._fill_screen_gaps(job, audio, segment, result, directory)
            return result

    @staticmethod
    def _reliable_screen(job: VideoJob, segment: Segment, screen: list[Transcript] | None) -> bool:
        """Require dialogue throughout the sampled interval and reasonable speech coverage."""
        if not screen or segment.silent or any(item.source != "screen" for item in screen):
            return False
        text = " ".join(item.cue.text for item in screen)
        assessment = assess_speech(text, segment, 0, job.language)
        return assessment.source == "speech" and not assessment.uncertain

    def _prefer_screen(self, job: VideoJob, index: int) -> bool:
        """Prefer verified hard subtitles persistently, or fall back after two consecutive OCR recoveries."""
        if job.force_audio:
            return False
        if job.hard_subtitles is True:
            return True
        if index % ASR_RECHECK_INTERVAL == 0:
            return False
        # Workers can finish out of order. Use the latest completed pair on the timeline.
        latest = next((i for i in range(index - 1, 0, -1) if i in job.segments), -1)
        if latest < 1 or latest - 1 not in job.segments:
            return False
        sample_indices = (latest - 1, latest)
        if not all(self._reliable_screen(job, job.plan[i], job.segments[i]) for i in sample_indices):
            return False
        # Repeated fixed text (for example a logo) is insufficient evidence of dialogue.
        first, second = (
            frozenset("".join(c.casefold() for c in item.cue.text if c.isalnum()) for item in job.segments[i])
            for i in sample_indices
        )
        return first != second

    def _run_segments(self, job: VideoJob, source: Path, media: Video, audio: Path) -> None:
        """Drain started segments and stop dispatching when a pause is requested."""
        remaining = iter(i for i in range(len(job.plan)) if i not in job.segments)
        failure = None
        pending = {}
        with ThreadPoolExecutor(max_workers=SEGMENT_WORKERS, thread_name_prefix="subtitle") as pool:
            while True:
                while failure is None and len(pending) < SEGMENT_WORKERS:
                    with self._lock:
                        if job.pause_requested:
                            break
                        index = next(remaining, None)
                        if index is None:
                            break
                        prefer_screen = self._prefer_screen(job, index)
                        future = pool.submit(self._recognize, job, source, media, audio, index, prefer_screen)
                        pending[future] = index
                if not pending:
                    break
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    index = pending.pop(future)
                    try:
                        result = future.result()
                    except Exception as error:
                        failure = failure or error
                    else:
                        with self._lock:
                            job.segments[index] = result
                            job.updated = time.monotonic()
        if failure:
            raise failure
        self._checkpoint(job)

    def _transcribe(self, job: VideoJob, source: Path, media: Video) -> None:
        if media.duration > 0 and job.start_seconds is not None and job.start_seconds >= media.duration:
            raise MediaError(
                f"开始时间（{format_time_seconds(job.start_seconds)}）超过了视频总时长（{format_time_seconds(media.duration)}）。"
            )
        audio = job.path / "audio.wav"
        if not audio.is_file():
            self._update(job, "audio", "正在提取音频。")
            time_kwargs: dict[str, float] = {}
            if job.start_seconds is not None:
                time_kwargs["start_seconds"] = job.start_seconds
            if job.end_seconds is not None:
                time_kwargs["end_seconds"] = job.end_seconds
            job.tools.extract_audio(source, audio, media.audio, media.duration, **time_kwargs)
        if not job.plan:
            self._update(job, "audio", "正在分析语音活动和停顿。")
            with wave.open(str(audio), "rb") as stream:
                plan = plan_audio(stream)
            if not plan:
                if self._has_time_range(job):
                    range_label = format_time_range(job.start_seconds, job.end_seconds)
                    raise MediaError(f"指定时间段（{range_label}）内没有可转写的音频内容，请检查时间范围。")
                raise MediaError("视频音轨没有可转写的内容。")
            self._update(job, "transcribing", "正在分段转写并核对画面字幕。", plan=plan)
        else:
            self._update(job, "transcribing", "正在继续处理未完成的片段。")
        self._update(
            job, "transcribing",
            "正在分段识别，自动根据语音质量选择画面字幕补充。",
        )
        self._run_segments(job, source, media, audio)
        cues, notices = assemble(job.plan, job.segments, job.language)
        if not any(cue.text.strip() for cue in cues):
            raise MediaError("音频转写完成，但没有识别到可用的文字。")
        if job.notice:
            notices.insert(0, job.notice)
        source_type = "screen_ocr" if any(
            item.source == "screen" for result in job.segments.values() for item in result
        ) else "asr"
        if source_type == "screen_ocr":
            notices.insert(0, "已结合语音识别和画面字幕，根据各片段的识别情况选择结果。")
            if job.screen_crop_ratio == BOTTOM_SUBTITLE_CROP_RATIO:
                notices.insert(1, "已定位画面底部的目标语种字幕行并单独识别。")
        self._complete(job, cues, source=source_type, notice=" ".join(notices) or None)

    def _complete(self, job: VideoJob, cues: list[Cue], *, source: str, notice: str | None = None) -> None:
        documents = render_documents(
            job.title,
            cues,
            source in {"asr", "screen_ocr"},
            job.language,
            start_seconds=job.start_seconds,
            end_seconds=job.end_seconds,
        )
        job.folder.cleanup()
        updates: dict = {"documents": documents, "source": source}
        if notice is not None:
            updates["notice"] = notice
        self._update(job, "ready", "材料已生成。", **updates)
