"""FastAPI web application entry point and HTTP API routes."""

import asyncio
import csv
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Annotated, Literal

from dotenv import load_dotenv
from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from .anki_csv import export_cards, render_card, validate_template
from .anki_package import export_package, make_transfer_zip
from .anki_workspace import AnkiWorkspaceStore, WorkspaceConflict, WorkspaceUnavailable
from .audio_cache import AudioCache, AudioCacheError
from .bilibili import BilibiliError, bilibili_auth_status, has_bilibili_auth, normalize_bilibili_url
from .candidate_picker import CandidatePickers
from .cards import Candidate, Card, WorkspaceCard
from .deepseek import (
    TRANSLATION_TEXT_LIMIT, SpeechError, Voice, api_key, generate_cards, organize_reading, translate_to_language,
)
from .furigana import annotate_blocks
from .japanese_pitch import display_accent, headword_accent
from .image_ocr import (
    IMAGE_FILE_LIMIT,
    MAX_IMAGES_PER_BATCH,
    ImageOCRError,
    extract_image_english,
    render_image_markdown,
)
from .markdown_source import MAX_CANDIDATES, card_example, extract_candidates
from .languages import Language, LANGUAGE_LABELS, MATERIAL_LABELS
from .narration import Narration, prune_narrations
from .narration_access import COOKIE_NAME, GRANT_SECONDS, issue_grant, permits_playback
from .session_tracker import ClientSessionTracker
from .subtitle_library import DocumentSource, LibraryConflict, LibraryUnavailable, ReadingEdit, SubtitleLibrary
from .utils import content_disposition, safe_stem, sanitize_filename
from .video_jobs import TOOLS_MISSING, JobConflict, VideoJobs
from .voicevox import VoicevoxError, stop_engine


APP_DIR = Path(__file__).resolve().parent
PROJECT_DIR = APP_DIR.parent
APP_ID = "anki_app"
APP_NAME = "语言学习助手"
DEFAULT_TEMPLATE = PROJECT_DIR / "others" / "anki模板.csv"
JAPANESE_TEMPLATE = PROJECT_DIR / "others" / "模板-日语.csv"
FILE_LIMIT = 2 * 1024 * 1024
BATCH_SIZE = 8
JOB_NOT_FOUND = "视频任务不存在或已经过期。"
SUBTITLE_NOT_FOUND = "找不到此语料文档，请检查学习语言或刷新列表。"
SUBTITLE_SOURCE_LABELS = {
    "translation": "中文翻译",
    "image": "图片识别",
    "paste": "粘贴原文",
    "asr": "DeepSeek 语音转写",
    "screen_ocr": "语音 / 画面字幕识别",
    "subtitles": "视频内嵌字幕",
    "bilibili_subtitles": "Bilibili 字幕",
}
LOGGER = logging.getLogger(__name__)

load_dotenv(PROJECT_DIR / ".env")
video_jobs = VideoJobs(PROJECT_DIR)
subtitle_library = SubtitleLibrary(PROJECT_DIR / "data" / "subtitles.sqlite3")
anki_workspace = AnkiWorkspaceStore(PROJECT_DIR / "data" / "anki_workspace.sqlite3")
candidate_pickers = CandidatePickers()
audio_cache = AudioCache(PROJECT_DIR / "data" / "pronunciations")
session_tracker = ClientSessionTracker()


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    yield
    stop_engine()
    video_jobs.shutdown()
    candidate_pickers.clear()


app = FastAPI(title=APP_NAME, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")


def learning_language(request: Request) -> Language:
    return "ja" if request.cookies.get("anki-language") == "ja" else "en"


def language_context(request: Request) -> dict:
    language = learning_language(request)
    try:
        counts = anki_workspace.counts()
    except WorkspaceUnavailable:
        LOGGER.warning("Anki workspace counts unavailable during template render")
        counts = {"en": 0, "ja": 0}
    return {
        "learning_language": language,
        "language_label": LANGUAGE_LABELS[language],
        "material_label": MATERIAL_LABELS[language],
        "app_name": APP_NAME,
        "anki_counts": counts,
    }


templates = Jinja2Templates(directory=APP_DIR / "templates", context_processors=[language_context])


def static_url(path: str) -> str:
    """Build a cache-busted static asset URL using file mtime."""
    clean = path.lstrip("/")
    file_path = APP_DIR / "static" / clean
    try:
        version = file_path.stat().st_mtime_ns
    except OSError:
        version = 0
    return f"/static/{clean}?v={version}"


templates.env.globals["static_url"] = static_url
templates.env.globals["session_tracking_enabled"] = lambda: session_tracker.enabled


@app.exception_handler(JobConflict)
async def _handle_job_conflict(_: Request, error: JobConflict) -> JSONResponse:
    return JSONResponse(status_code=409, content={"detail": str(error)})


@app.exception_handler(LibraryUnavailable)
async def _handle_library_unavailable(_: Request, error: LibraryUnavailable) -> JSONResponse:
    LOGGER.error("Subtitle library unavailable", exc_info=error)
    return JSONResponse(status_code=503, content={"detail": str(error)})


@app.exception_handler(WorkspaceUnavailable)
async def _handle_workspace_unavailable(_: Request, error: WorkspaceUnavailable) -> JSONResponse:
    LOGGER.error("Anki workspace unavailable", exc_info=error)
    return JSONResponse(status_code=503, content={"detail": str(error)})


@app.exception_handler(WorkspaceConflict)
async def _handle_workspace_conflict(_: Request, error: WorkspaceConflict) -> JSONResponse:
    return JSONResponse(status_code=409, content={"detail": str(error), "workspace": error.workspace})


class GenerationInput(Candidate):
    preserve_example: bool = Field(default=False, exclude=True)

    def for_generation(self) -> Candidate:
        # Older workspaces store whole sentences without mark offsets. Never guess
        # the occurrence when a phrase appears more than once.
        if self.preserve_example or not self.term or self.example.count(self.term) != 1:
            return self
        start = self.example.index(self.term)
        example = card_example(self.example, start, start + len(self.term), self.language)
        return self.model_copy(update={"example": example})


class GenerateRequest(BaseModel):
    candidates: Annotated[list[GenerationInput], Field(min_length=1, max_length=BATCH_SIZE)]


TextMode = Literal["translate", "organize"]
TEXT_TIMEOUTS = {"threshold": 500, "short": 30, "long": 120}


class TranslationRequest(BaseModel):
    mode: TextMode = "translate"
    text: Annotated[str, Field(max_length=TRANSLATION_TEXT_LIMIT)]
    title: Annotated[str, Field(max_length=100)] = ""
    language: Language = "en"


class FuriganaRequest(BaseModel):
    blocks: Annotated[list[str], Field(max_length=1000)] = Field(default_factory=list)


class AudioOptions(BaseModel):
    voice_id: Voice = "stella"
    include_example: bool = True


class ExportRequest(AudioOptions):
    cards: Annotated[list[Card], Field(min_length=1)]
    source_name: Annotated[str, Field(max_length=255)] = "anki"
    deck_name: Annotated[str, Field(max_length=255)] | None = None


class AudioRequest(AudioOptions):
    card: Card
    regenerate: Literal["entry", "example"] | None = None
    part: Literal["entry", "example"] | None = None


class NarrationRequest(BaseModel):
    expected_saved_at: str
    voice_id: Voice
    index: Annotated[int, Field(ge=0)]


class AudioStatusRequest(AudioOptions):
    cards: Annotated[list[Card], Field(min_length=1, max_length=2000)]


class TrackRequest(BaseModel):
    index: int | None


class BilibiliRequest(BaseModel):
    url: Annotated[str, Field(min_length=1, max_length=2048)]
    language: Language = "en"
    start_seconds: float | int | str | None = None
    end_seconds: float | int | str | None = None


class SaveSubtitleRequest(BaseModel):
    reading: str | ReadingEdit
    update_only: bool = False
    expected_saved_at: str | None = None
    previous_submission: str | None = None


class SaveDocumentRequest(BaseModel):
    source: DocumentSource = "translation"
    language: Language
    markdown: Annotated[str, Field(min_length=1, max_length=FILE_LIMIT)]
    identifier: Annotated[str, Field(min_length=1, max_length=100)] | None = None
    title: Annotated[str, Field(max_length=100)] = ""


class WorkspaceCandidate(Candidate):
    source: Annotated[str, Field(max_length=255)] = "未命名材料"


class WorkspaceSaveRequest(BaseModel):
    language: Language = "en"
    candidates: list[WorkspaceCandidate] = Field(default_factory=list)
    selected: list[int] = Field(default_factory=list)
    cards: list[tuple[int, WorkspaceCard]] = Field(default_factory=list)
    generated: list[int] = Field(default_factory=list)
    activeId: int | None = None
    voiceId: Voice = "stella"
    expected_updated_at: Annotated[str, Field(max_length=64)] | None = None


class WorkspacePatchRequest(BaseModel):
    language: Language = "en"
    expected_updated_at: Annotated[str, Field(max_length=64)] | None = None
    upsert_candidates: list[WorkspaceCandidate] = Field(default_factory=list)
    delete_candidates: list[int] = Field(default_factory=list)
    upsert_cards: list[tuple[int, WorkspaceCard]] = Field(default_factory=list)
    delete_cards: list[int] = Field(default_factory=list)
    add_selected: list[int] = Field(default_factory=list)
    remove_selected: list[int] = Field(default_factory=list)
    add_generated: list[int] = Field(default_factory=list)
    remove_generated: list[int] = Field(default_factory=list)
    activeId: int | None = None
    voiceId: Voice | None = None


class WorkspacePositionRequest(BaseModel):
    language: Language
    activeId: Annotated[int, Field(strict=True, ge=-(2**53 - 1), le=2**53 - 1)]
    expected_updated_at: Annotated[str, Field(min_length=1, max_length=64)]


class WorkspaceAddCandidatesRequest(BaseModel):
    language: Language = "en"
    source_name: Annotated[str, Field(max_length=255)] = "未命名材料"
    candidates: list[Candidate] = Field(default_factory=list)


class PickedCandidatesRequest(BaseModel):
    ids: Annotated[list[Annotated[int, Field(gt=0)]], Field(min_length=1)]


def read_upload(file: UploadFile, extension: str) -> bytes:
    """Validate file extension and read bounded UTF-8 text uploads."""
    if Path(file.filename or "").suffix.lower() != extension:
        raise HTTPException(400, f"请选择 {extension} 文件。")
    contents = file.file.read(FILE_LIMIT + 1)
    if len(contents) > FILE_LIMIT:
        raise HTTPException(413, f"{extension} 文件请控制在 2 MB 以内。")
    if not contents:
        raise HTTPException(400, f"{extension} 文件为空。")
    return contents


def _require_media_tools():
    tools = video_jobs.media_tools()
    if tools is None:
        raise HTTPException(503, TOOLS_MISSING)
    return tools


def _render_video_page(request: Request, saved: str | None = None) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request,
        name="video.html",
        context={
            "current_page": "library" if saved is not None else "video",
            "saved_id": saved,
            "source_labels": SUBTITLE_SOURCE_LABELS,
            "tools_ready": saved is None and bool(video_jobs.media_tools()),
            "deepseek_ready": bool(api_key()),
            "bilibili_auth_ready": saved is None and has_bilibili_auth(PROJECT_DIR),
        },
    )


@app.get("/", response_class=HTMLResponse)
def index(request: Request, saved: str | None = None) -> HTMLResponse:
    return _render_video_page(request, saved)


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok", "app": APP_ID, "title": app.title}


@app.get("/api/client-session")
async def client_session(request: Request) -> StreamingResponse:
    async def event_stream() -> AsyncIterator[str]:
        session_tracker.connect()
        try:
            yield "event: connected\ndata: ok\n\n"
            ticks = 0
            while not session_tracker.stopping:
                if await request.is_disconnected():
                    break
                await asyncio.sleep(0.35)
                ticks += 1
                if ticks >= 40:
                    ticks = 0
                    yield ": keepalive\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            session_tracker.disconnect()

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/video", response_class=HTMLResponse)
def video_page(request: Request, saved: str | None = None) -> HTMLResponse:
    return _render_video_page(request, saved)


@app.get("/image", response_class=HTMLResponse)
def image_page(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request,
        name="image.html",
        context={
            "current_page": "image",
            "deepseek_ready": bool(api_key()),
            "max_image_mb": IMAGE_FILE_LIMIT // (1024 * 1024),
            "max_images": MAX_IMAGES_PER_BATCH,
        },
    )


@app.post("/api/image/extract")
async def extract_image_text(
    image: Annotated[UploadFile, File()],
    english_only: Annotated[bool, Form()] = True,
    language: Annotated[Language, Form()] = "en",
):
    contents = await image.read(IMAGE_FILE_LIMIT + 1)
    if not contents:
        raise HTTPException(400, "请选择一张非空图片文件。")
    if len(contents) > IMAGE_FILE_LIMIT:
        raise HTTPException(413, f"单张图片请控制在 {IMAGE_FILE_LIMIT // (1024 * 1024)} MB 以内。")
    try:
        text = await asyncio.to_thread(extract_image_english, contents, english_only=english_only, language=language)
    except ImageOCRError as error:
        raise HTTPException(error.status_code, str(error)) from error
    title = safe_stem(image.filename or "", default="图片材料", max_length=100)
    return {
        "filename": image.filename or f"{title}.png",
        "title": title,
        "text": text,
        "markdown": render_image_markdown(title, text) if text else "",
        "empty": not bool(text),
    }


@app.get("/anki", response_class=HTMLResponse)
def anki_page(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "current_page": "anki",
            "deepseek_ready": bool(api_key()),
            "batch_size": BATCH_SIZE,
        },
    )


@app.get("/translate", response_class=HTMLResponse)
def translation_page(request: Request, mode: TextMode = "translate") -> HTMLResponse:
    return templates.TemplateResponse(
        request=request,
        name="translation.html",
        context={
            "current_page": "translate",
            "organize": mode == "organize",
            "deepseek_ready": bool(api_key()),
            "text_limit": TRANSLATION_TEXT_LIMIT,
            "text_timeouts": TEXT_TIMEOUTS,
        },
    )


async def _wait_for_disconnect(request: Request) -> None:
    # FastAPI has already consumed the JSON body.
    while (await request.receive())["type"] != "http.disconnect":
        continue


@app.post("/api/translate")
async def process_text(payload: TranslationRequest, request: Request):
    organize = payload.mode == "organize"
    text = payload.text.strip()
    if not text:
        raise HTTPException(400, "请输入要整理的原文。" if organize else "请输入需要翻译的中文内容。")
    process = organize_reading if organize else translate_to_language
    seconds = TEXT_TIMEOUTS["short" if len(text) <= TEXT_TIMEOUTS["threshold"] else "long"]
    work = asyncio.create_task(process(text, payload.language))
    disconnected = asyncio.create_task(_wait_for_disconnect(request))
    try:
        done, _ = await asyncio.wait(
            (work, disconnected), timeout=seconds, return_when=asyncio.FIRST_COMPLETED,
        )
        if disconnected in done:
            raise HTTPException(499, "客户端已断开。")
        if not done:
            action = "整理" if organize else "翻译"
            raise HTTPException(504, f"DeepSeek {action}超时，请稍后重试。")
        markdown = work.result()
    except ValueError as error:
        raise HTTPException(502 if api_key() else 503, str(error)) from error
    finally:
        work.cancel()
        disconnected.cancel()
        await asyncio.gather(work, disconnected, return_exceptions=True)
    raw_title = payload.title.strip()
    if raw_title.lower().endswith(".md"):
        raw_title = raw_title[:-3]
    default_title = "Japanese translation" if payload.language == "ja" else "English translation"
    if organize:
        default_title = MATERIAL_LABELS[payload.language] + "阅读材料"
    title = sanitize_filename(raw_title, default=default_title, max_length=100)
    return {"title": title, "markdown": markdown}


@app.post("/api/furigana")
def japanese_furigana(payload: FuriganaRequest) -> JSONResponse:
    if sum(len(block) for block in payload.blocks) > 200_000:
        raise HTTPException(413, "文本过长，无法一次性生成假名注音。")
    return JSONResponse({"blocks": annotate_blocks(payload.blocks)})


@app.get("/api/video/library")
def list_documents(language: Language, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return subtitle_library.list_entries(language)


@app.post("/api/translate/library", include_in_schema=False)
@app.post("/api/library/documents")
def save_document(payload: SaveDocumentRequest):
    markdown = payload.markdown.strip("\r\n")
    if not markdown.strip():
        raise HTTPException(400, "请输入要加入语料库的内容。")
    title = payload.title.strip()
    if title.lower().endswith(".md"):
        title = title[:-3]
    title = sanitize_filename(title, default="")
    if payload.identifier is None and not title:
        raise HTTPException(400, "请输入新文档名称。")
    try:
        saved = subtitle_library.append_document(
            payload.language, markdown, source=payload.source, identifier=payload.identifier, title=title,
        )
        if payload.identifier:
            prune_narrations(subtitle_library, payload.identifier)
        return saved
    except KeyError as error:
        raise HTTPException(404, SUBTITLE_NOT_FOUND) from error


@app.get("/video/library", response_class=HTMLResponse)
def video_library_page(request: Request) -> HTMLResponse:
    entries, error_message = [], None
    try:
        entries = subtitle_library.list_entries(learning_language(request))
    except LibraryUnavailable as error:
        LOGGER.exception("Subtitle library unavailable")
        error_message = str(error)
    return templates.TemplateResponse(
        request=request,
        name="video_library.html",
        context={
            "current_page": "library",
            "deepseek_ready": bool(api_key()),
            "entries": entries,
            "source_labels": SUBTITLE_SOURCE_LABELS,
            "error_message": error_message,
        },
        status_code=503 if error_message else 200,
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/video/library/{identifier}")
def get_saved_subtitle(identifier: str, response: Response):
    try:
        entry = subtitle_library.get(identifier)
    except KeyError as error:
        raise HTTPException(404, SUBTITLE_NOT_FOUND) from error
    response.headers["Cache-Control"] = "no-store"
    return entry


def _completed_video_job(identifier: str) -> dict:
    try:
        job = video_jobs.status(identifier)
    except KeyError as error:
        raise HTTPException(404, JOB_NOT_FOUND) from error
    if job["state"] != "ready":
        raise JobConflict("视频处理完成后才能保存字幕。")
    return job


@app.put("/api/video/library/{identifier}")
def save_subtitle(identifier: str, payload: SaveSubtitleRequest, background_tasks: BackgroundTasks):
    load_job = None if payload.update_only else _completed_video_job
    try:
        saved = subtitle_library.save(
            identifier, payload.reading, load_job,
            expected_saved_at=payload.expected_saved_at, previous_submission=payload.previous_submission,
        )
        background_tasks.add_task(prune_narrations, subtitle_library, identifier)
        return saved
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    except LibraryConflict as error:
        raise HTTPException(409, str(error)) from error
    except KeyError as error:
        raise HTTPException(404, SUBTITLE_NOT_FOUND) from error


@app.delete("/api/video/library/{identifier}")
def delete_subtitle(identifier: str):
    try:
        subtitle_library.delete(identifier)
        prune_narrations(subtitle_library, identifier)
    except KeyError as error:
        raise HTTPException(404, SUBTITLE_NOT_FOUND) from error
    return {"id": identifier}


@contextmanager
def _narration(identifier: str, expected_saved_at: str | None = None):
    try:
        yield Narration(subtitle_library, identifier, expected_saved_at)
    except KeyError as error:
        raise HTTPException(404, SUBTITLE_NOT_FOUND) from error
    except LibraryConflict as error:
        raise HTTPException(409, str(error)) from error
    except AudioCacheError as error:
        raise HTTPException(error.status_code, str(error)) from error
    except SpeechError as error:
        raise HTTPException(502 if api_key() else 503, str(error)) from error
    except OSError as error:
        raise HTTPException(507, "无法读写朗读音频，请检查磁盘空间和文件权限。") from error


@app.get("/api/video/library/{identifier}/narration")
def narration_status(identifier: str, expected_saved_at: str, request: Request, response: Response):
    with _narration(identifier, expected_saved_at) as narration:
        return _narration_status(narration, request, response)


def _narration_status(narration: Narration, request: Request, response: Response) -> dict:
    response.headers["Cache-Control"] = "no-store"
    status = narration.status()
    urls = status["playback_urls"] = {}
    for voice, take in status["voices"].items():
        if not take["ready"]:
            continue
        path = request.url_for(
            "stream_narration", identifier=narration.identifier, voice_id=voice, version=narration.version,
        ).path
        response.set_cookie(
            COOKIE_NAME, issue_grant(path), path=path, max_age=GRANT_SECONDS,
            httponly=True, samesite="strict", secure=request.url.scheme == "https",
        )
        urls[voice] = path
    return status


@app.post("/api/video/library/{identifier}/narration")
def generate_narration(identifier: str, payload: NarrationRequest, request: Request, response: Response):
    with _narration(identifier, payload.expected_saved_at) as narration:
        tools = video_jobs.media_tools()
        narration.generate(payload.voice_id, payload.index, tools.ffmpeg if tools else None)
        return _narration_status(narration, request, response)


@app.get("/api/video/library/{identifier}/narration/{voice_id}/{version}.mp3")
@app.head("/api/video/library/{identifier}/narration/{voice_id}/{version}.mp3", include_in_schema=False)
def play_narration(identifier: str, voice_id: Voice, version: str):
    with _narration(identifier) as narration:
        path = narration.folder / voice_id / "reading.mp3"
        if version != narration.version or not path.is_file():
            raise HTTPException(404, "该朗读音频尚未生成或已删除。")
        return FileResponse(path, media_type="audio/mpeg", headers={"Cache-Control": "private, no-store"})


@app.get("/media/narration/{identifier}/{voice_id}/{version}.mp3", include_in_schema=False)
@app.head("/media/narration/{identifier}/{voice_id}/{version}.mp3", include_in_schema=False)
def stream_narration(request: Request, identifier: str, voice_id: Voice, version: str):
    if not permits_playback(request.url.path, request.cookies.get(COOKIE_NAME, "")):
        raise HTTPException(403, "朗读播放授权已失效，请在文档中重新播放。", headers={"Cache-Control": "no-store"})
    return play_narration(identifier, voice_id, version)


@app.delete("/api/video/library/{identifier}/narration/{voice_id}")
def delete_narration(identifier: str, voice_id: Voice, expected_saved_at: str, request: Request, response: Response):
    with _narration(identifier, expected_saved_at) as narration:
        narration.delete(voice_id)
        return _narration_status(narration, request, response)


@app.post("/api/video/jobs", status_code=202)
def create_video_job(
    video: Annotated[UploadFile, File()],
    language: Annotated[Language, Form()] = "en",
    start_seconds: Annotated[str | None, Form()] = None,
    end_seconds: Annotated[str | None, Form()] = None,
):
    tools = _require_media_tools()
    if not video.filename or video.size == 0:
        raise HTTPException(400, "请选择一个非空视频文件。")
    try:
        return video_jobs.create(
            video.filename,
            video.file,
            tools,
            language=language,
            start_seconds=start_seconds,
            end_seconds=end_seconds,
        )
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    except OSError as error:
        raise HTTPException(507, "无法暂存视频，请检查本地磁盘空间。") from error


@app.get("/api/bilibili/auth-status")
def get_bilibili_auth_status(response: Response, refresh: bool = False):
    response.headers["Cache-Control"] = "no-store"
    return bilibili_auth_status(PROJECT_DIR, force=refresh)


@app.post("/api/video/jobs/bilibili", status_code=202)
def create_bilibili_job(payload: BilibiliRequest):
    try:
        url = normalize_bilibili_url(payload.url)
    except BilibiliError as error:
        raise HTTPException(400, str(error)) from error
    tools = _require_media_tools()
    try:
        return video_jobs.create_bilibili(
            url,
            tools,
            language=payload.language,
            start_seconds=payload.start_seconds,
            end_seconds=payload.end_seconds,
        )
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    except OSError as error:
        raise HTTPException(507, "无法暂存音视频，请检查本地磁盘空间。") from error


@app.get("/api/video/jobs/{identifier}")
def video_status(identifier: str):
    try:
        return video_jobs.status(identifier)
    except KeyError as error:
        raise HTTPException(404, JOB_NOT_FOUND) from error


@app.post("/api/video/jobs/{identifier}/track", status_code=202)
def select_video_track(identifier: str, payload: TrackRequest):
    try:
        return video_jobs.select(identifier, payload.index)
    except KeyError as error:
        raise HTTPException(404, JOB_NOT_FOUND) from error


@app.post("/api/video/jobs/{identifier}/retry", status_code=202)
def retry_video_job(identifier: str):
    try:
        return video_jobs.retry(identifier)
    except KeyError as error:
        raise HTTPException(404, JOB_NOT_FOUND) from error


@app.post("/api/video/jobs/{identifier}/pause", status_code=202)
def pause_video_job(identifier: str):
    try:
        return video_jobs.pause(identifier)
    except KeyError as error:
        raise HTTPException(404, JOB_NOT_FOUND) from error


@app.post("/api/video/jobs/{identifier}/resume", status_code=202)
def resume_video_job(identifier: str):
    try:
        return video_jobs.resume(identifier)
    except KeyError as error:
        raise HTTPException(404, JOB_NOT_FOUND) from error


@app.get("/api/video/jobs/{identifier}/download")
def download_video_markdown(identifier: str, version: Literal["reading", "subtitles"]):
    try:
        title, markdown = video_jobs.download(identifier, version)
    except KeyError as error:
        raise HTTPException(404, JOB_NOT_FOUND) from error
    return Response(
        markdown,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": content_disposition(f"{title}-{version}.md", fallback=f"{version}.md")},
    )


@app.get("/api/workspace")
def get_workspace(language: Language = "en") -> JSONResponse:
    return JSONResponse(anki_workspace.get(language), headers={"Cache-Control": "no-store"})


@app.get("/api/workspace/counts")
def get_workspace_counts(response: Response):
    response.headers["Cache-Control"] = "no-store"
    return anki_workspace.counts()


@app.put("/api/workspace")
def save_workspace(payload: WorkspaceSaveRequest, compact: bool = False):
    return anki_workspace.save(
        payload.language, payload.model_dump(), expected_updated_at=payload.expected_updated_at,
        compact=compact,
    )


@app.patch("/api/workspace")
def patch_workspace(payload: WorkspacePatchRequest, compact: bool = False):
    changes = payload.model_dump(exclude_unset=True, exclude={"language", "expected_updated_at"})
    return anki_workspace.patch(
        payload.language,
        changes,
        expected_updated_at=payload.expected_updated_at,
        compact=compact,
    )


@app.put("/api/workspace/position")
def save_workspace_position(payload: WorkspacePositionRequest):
    try:
        return anki_workspace.save_position(payload.language, payload.activeId, payload.expected_updated_at)
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@app.post("/api/workspace/candidates")
def add_workspace_candidates(payload: WorkspaceAddCandidatesRequest):
    return anki_workspace.add_candidates(
        payload.language,
        payload.source_name,
        [candidate.model_dump() for candidate in payload.candidates],
    )


@app.post("/api/extract")
def extract(
    markdown: Annotated[UploadFile, File()],
    template: Annotated[UploadFile | None, File()] = None,
    language: Annotated[Language, Form()] = "en",
    choose_candidates: Annotated[bool, Form()] = False,
):
    source = read_upload(markdown, ".md")
    default_template = JAPANESE_TEMPLATE if language == "ja" else DEFAULT_TEMPLATE
    if template:
        template_contents = read_upload(template, ".csv")
    else:
        try:
            template_contents = default_template.read_bytes()
        except OSError as error:
            raise HTTPException(500, f"内置 Anki 模板文件缺失，请检查 others/{default_template.name}。") from error
    try:
        text = source.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise HTTPException(400, "请将材料文件保存为 UTF-8 后重新上传。") from error
    try:
        validate_template(template_contents, language)
    except UnicodeDecodeError as error:
        raise HTTPException(400, "请将 CSV 模板保存为 UTF-8 后重新上传。") from error
    except (ValueError, csv.Error) as error:
        raise HTTPException(400, f"无法使用 CSV 模板。{error}") from error
    try:
        candidates = extract_candidates(text, language, limit=None if choose_candidates else MAX_CANDIDATES)
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    return JSONResponse({
        "source_name": markdown.filename,
        "template_name": template.filename if template else default_template.name,
        "candidates": [candidate.model_dump() for candidate in candidates],
    })


@app.post("/api/candidate-picker", status_code=201)
def open_candidate_picker(
    markdown: Annotated[UploadFile, File()],
    language: Annotated[Language, Form()] = "en",
):
    source = read_upload(markdown, ".md")
    try:
        text = source.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise HTTPException(400, "请将材料文件保存为 UTF-8 后重新上传。") from error
    source_name = Path(markdown.filename or "未命名材料.md").name[:255]
    identifier = candidate_pickers.open(text, source_name, language)
    return get_candidate_page(identifier)


@app.post("/api/video/library/{identifier}/candidate-picker", status_code=201)
def open_saved_candidate_picker(identifier: str, expected_saved_at: str):
    try:
        reading, language, title, saved_at = subtitle_library.reading_snapshot(identifier)
    except KeyError as error:
        raise HTTPException(404, SUBTITLE_NOT_FOUND) from error
    if saved_at != expected_saved_at:
        raise HTTPException(409, "语料文档已更新。")
    source_name = title if title.lower().endswith(".md") else f"{title}.md"
    return get_candidate_page(candidate_pickers.open(reading, source_name, language))


@app.get("/api/candidate-picker/{identifier}")
def get_candidate_page(
    identifier: str,
    page: Annotated[int, Query(ge=1)] = 1,
    query: Annotated[str, Query(max_length=240)] = "",
):
    try:
        return candidate_pickers.page(identifier, page, query)
    except KeyError as error:
        raise HTTPException(404, "标词列表已关闭，请重新打开。") from error


@app.post("/api/candidate-picker/{identifier}/save")
def save_candidate_selection(identifier: str, payload: PickedCandidatesRequest):
    try:
        source_name, language, candidates = candidate_pickers.select(identifier, payload.ids)
    except KeyError as error:
        raise HTTPException(404, "标词列表已关闭，请重新打开。") from error
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    return anki_workspace.add_candidates(language, source_name, candidates, compact=True)


@app.delete("/api/candidate-picker/{identifier}", status_code=204)
def close_candidate_picker(identifier: str):
    candidate_pickers.close(identifier)


@app.post("/api/generate", response_model=list[Card])
def generate(payload: GenerateRequest):
    try:
        return generate_cards([item.for_generation() for item in payload.candidates])
    except ValueError as error:
        raise HTTPException(502 if api_key() else 503, str(error)) from error


@app.post("/api/preview")
def preview(card: Card, voice_id: Voice = "stella", include_example: bool = True):
    front, back = render_card(card)
    audio, legacy = audio_cache.lookup_card(card, voice_id, include_example=include_example)
    result = {"front": front, "back": back, "audio": audio, "legacy_audio": legacy}
    if card.language == "ja" and card.entry and " … " not in card.focus:
        accent = headword_accent(card.entry, card.entry_reading or card.entry, card.pitch)
        if display_accent(accent) != display_accent(card.pitch):
            result["suggested_pitch"] = accent
    return result


@app.post("/api/audio/status")
def audio_status(payload: AudioStatusRequest):
    return {
        "items": audio_cache.inspect_cards(
            payload.cards, payload.voice_id, include_example=payload.include_example,
        ),
    }


@app.post("/api/audio/generate")
def generate_audio(payload: AudioRequest):
    tools = video_jobs.media_tools()
    try:
        return audio_cache.generate_card(
            payload.card, payload.voice_id, tools.ffmpeg if tools else None, include_example=payload.include_example,
            regenerate=payload.regenerate, part=payload.part,
        )
    except (AudioCacheError, VoicevoxError) as error:
        raise HTTPException(error.status_code, str(error)) from error
    except SpeechError as error:
        raise HTTPException(502 if api_key() else 503, str(error)) from error


@app.get("/api/audio/{filename}")
@app.head("/api/audio/{filename}", include_in_schema=False)
def get_audio(filename: str):
    path = audio_cache.media_path(filename)
    if path is None:
        raise HTTPException(404, "这段发音音频尚未生成或已删除。")
    return FileResponse(path, media_type="audio/mpeg", headers={"Cache-Control": "private, max-age=31536000, immutable"})


@app.post("/api/export")
def export(payload: ExportRequest) -> Response:
    try:
        contents, skipped = export_cards(payload.cards)
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    stem = safe_stem(payload.source_name, default="anki", max_length=100)
    suffix = "-anki-ja.csv" if all(card.language == "ja" for card in payload.cards) else "-anki.csv"
    return Response(
        contents,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": content_disposition(f"{stem}{suffix}", fallback="anki-ja.csv" if suffix == "-anki-ja.csv" else "anki.csv"),
            "X-Duplicate-Cards": str(skipped),
        },
    )


@app.post("/api/export/apkg")
def export_apkg(payload: ExportRequest, transfer_zip: bool = False) -> Response:
    try:
        contents, skipped, audio_count, missing = export_package(
            payload.cards, payload.voice_id, audio_cache, deck_name=payload.deck_name,
            include_example=payload.include_example,
        )
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    except OSError as error:
        raise HTTPException(507, "无法打包 Anki 牌组，请检查本地磁盘空间后重试。") from error
    stem = safe_stem(payload.source_name, default="anki", max_length=100)
    languages = {card.language for card in payload.cards}
    suffix = "-anki-ja.apkg" if languages == {"ja"} else "-anki.apkg"
    filename = f"{stem}{suffix}"
    media_type = "application/octet-stream"
    if transfer_zip:
        contents, filename = make_transfer_zip(contents, next(iter(languages)) if len(languages) == 1 else "mixed")
        media_type = "application/zip"
    return Response(
        contents,
        media_type=media_type,
        headers={
            "Content-Disposition": content_disposition(filename, fallback="anki-transfer.zip" if transfer_zip else "anki.apkg"),
            "X-Duplicate-Cards": str(skipped),
            "X-Audio-Count": str(audio_count),
            "X-Audio-Missing": str(missing),
        },
    )
