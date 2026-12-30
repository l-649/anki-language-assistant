"""Bilibili public video URL validation, subtitle fetching, and audio download via yt-dlp."""

import copy
import hashlib
import io
import json
import os
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from urllib.parse import parse_qs, urlsplit

from yt_dlp import YoutubeDL
from yt_dlp.networking.exceptions import RequestError
from yt_dlp.utils import DownloadError

from .video_markdown import Cue, parse_srt
from .languages import Language, matches_language


VIDEO_PATH = re.compile(r"/video/(BV[A-Za-z0-9]{10}|av[1-9][0-9]*)/?")
BILIBILI_HOSTS = {"bilibili.com", "www.bilibili.com", "m.bilibili.com"}
PROJECT_DIR = Path(__file__).resolve().parent.parent
AUTH_STATUS_TTL = 600.0
_AUTH_STATUS_LOCK = Lock()
_AUTH_STATUS_CACHE: tuple[tuple, float, dict] | None = None


def _clean_sessdata(raw: str) -> str:
    value = raw.strip().strip('"').strip("'")
    if value.upper().startswith("SESSDATA="):
        value = value.split("=", 1)[1]
    value = value.split(";", 1)[0].strip()
    if not value or any(ch in value for ch in ("\r", "\n", "\t")):
        return ""
    return value


def _resolve_cookies_path(project_dir: Path | None = None) -> Path | None:
    raw = os.getenv("BILIBILI_COOKIES_FILE", "").strip()
    if not raw:
        return None
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = (project_dir or PROJECT_DIR) / path
    return path if path.is_file() else None


def has_bilibili_auth(project_dir: Path | None = None) -> bool:
    """Return True when either BILIBILI_COOKIES_FILE or BILIBILI_SESSDATA is configured."""
    return _resolve_cookies_path(project_dir) is not None or bool(
        _clean_sessdata(os.getenv("BILIBILI_SESSDATA", ""))
    )


def _build_cookiefile(project_dir: Path | None = None) -> str | io.StringIO | None:
    if cookie_path := _resolve_cookies_path(project_dir):
        return str(cookie_path)
    if sessdata := _clean_sessdata(os.getenv("BILIBILI_SESSDATA", "")):
        return io.StringIO(
            "# Netscape HTTP Cookie File\n"
            f".bilibili.com\tTRUE\t/\tTRUE\t0\tSESSDATA\t{sessdata}\n"
        )
    return None


def _build_readonly_cookiefile(project_dir: Path | None = None) -> tuple[io.StringIO | None, str | None]:
    if cookie_path := _resolve_cookies_path(project_dir):
        try:
            return io.StringIO(cookie_path.read_text(encoding="utf-8", errors="replace")), "cookies_file"
        except OSError:
            return None, None
    if sessdata := _clean_sessdata(os.getenv("BILIBILI_SESSDATA", "")):
        return (
            io.StringIO(
                "# Netscape HTTP Cookie File\n"
                f".bilibili.com\tTRUE\t/\tTRUE\t0\tSESSDATA\t{sessdata}\n"
            ),
            "sessdata",
        )
    return None, None


def _auth_config_fingerprint(project_dir: Path | None = None) -> tuple:
    cookie_path = _resolve_cookies_path(project_dir)
    if cookie_path is not None:
        try:
            stat = cookie_path.stat()
            file_sig = (str(cookie_path), stat.st_mtime_ns, stat.st_size)
        except OSError:
            file_sig = (str(cookie_path), 0, 0)
        return ("cookies_file", file_sig, is_bilibili_direct_proxy())
    sessdata = _clean_sessdata(os.getenv("BILIBILI_SESSDATA", ""))
    if sessdata:
        digest = hashlib.sha256(sessdata.encode("utf-8")).hexdigest()
        return ("sessdata", digest, is_bilibili_direct_proxy())
    return ("none", None, is_bilibili_direct_proxy())


def invalidate_bilibili_auth_status() -> None:
    """Clear the cached Bilibili login status check."""
    global _AUTH_STATUS_CACHE
    with _AUTH_STATUS_LOCK:
        _AUTH_STATUS_CACHE = None


def bilibili_auth_status(project_dir: Path | None = None, *, force: bool = False) -> dict:
    """Check whether configured Bilibili cookies/SESSDATA are currently valid or expired."""
    global _AUTH_STATUS_CACHE
    fingerprint = _auth_config_fingerprint(project_dir)
    if fingerprint[0] == "none":
        return {
            "state": "unconfigured",
            "configured": False,
            "valid": False,
            "source": None,
            "message": "未配置 Bilibili Cookie，读取需登录字幕或降低 412 限流风险时请在 .env 中配置。",
        }

    now = time.monotonic()
    if not force:
        with _AUTH_STATUS_LOCK:
            if (
                _AUTH_STATUS_CACHE is not None
                and _AUTH_STATUS_CACHE[0] == fingerprint
                and now - _AUTH_STATUS_CACHE[1] < AUTH_STATUS_TTL
            ):
                return dict(_AUTH_STATUS_CACHE[2])

    cookiefile, source = _build_readonly_cookiefile(project_dir)
    if cookiefile is None:
        return {
            "state": "unconfigured",
            "configured": False,
            "valid": False,
            "source": None,
            "message": "未配置 Bilibili Cookie，读取需登录字幕或降低 412 限流风险时请在 .env 中配置。",
        }

    options: dict = {
        "quiet": True,
        "cachedir": False,
        "socket_timeout": 8,
        "cookiefile": cookiefile,
    }
    if is_bilibili_direct_proxy():
        options["proxy"] = ""

    result: dict
    cacheable = False
    try:
        with YoutubeDL(options) as downloader:
            with downloader.urlopen("https://api.bilibili.com/x/web-interface/nav") as response:
                data = json.loads(response.read(64 * 1024))
        code = data.get("code") if isinstance(data, dict) else None
        is_login = (data.get("data") or {}).get("isLogin") if isinstance(data, dict) else None
        if code == 0 and is_login is True:
            result = {
                "state": "valid",
                "configured": True,
                "valid": True,
                "source": source,
                "message": "Bilibili Cookie 有效。",
            }
            cacheable = True
        elif code == -101 or (code == 0 and is_login is False):
            result = {
                "state": "expired",
                "configured": True,
                "valid": False,
                "source": source,
                "message": "Bilibili Cookie 已过期，请重新导出并更新配置，否则可能触发 412 限流或无法读取字幕。",
            }
            cacheable = True
        else:
            result = {
                "state": "unknown",
                "configured": True,
                "valid": None,
                "source": source,
                "message": "暂时无法确认 Bilibili Cookie 状态，请稍后重试。",
            }
    except (RequestError, OSError, ValueError, TypeError):
        result = {
            "state": "unknown",
            "configured": True,
            "valid": None,
            "source": source,
            "message": "暂时无法校验 Bilibili Cookie 状态（网络异常或超时）。",
        }

    if cacheable:
        with _AUTH_STATUS_LOCK:
            _AUTH_STATUS_CACHE = (fingerprint, time.monotonic(), dict(result))
    return result


def is_bilibili_direct_proxy() -> bool:
    """Return True when BILIBILI_PROXY is explicitly configured for direct connections."""
    return os.getenv("BILIBILI_PROXY", "").strip().lower() == "direct"


class BilibiliError(Exception):
    """Error raised when a Bilibili URL or remote fetch fails."""

    def __init__(self, message: str, *, retryable: bool = False, status: int | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.status = status


def normalize_bilibili_url(url: str) -> str:
    """Validate and canonicalize a public Bilibili video URL to include ?p=<part>."""
    try:
        parts = urlsplit(url.strip())
    except ValueError as error:
        raise BilibiliError("请输入有效的 Bilibili 视频链接。") from error
    match = VIDEO_PATH.fullmatch(parts.path)
    if parts.scheme not in {"https", "http"} or parts.netloc.lower() not in BILIBILI_HOSTS or not match:
        raise BilibiliError("请输入 Bilibili 网页的 /video/BV… 或 /video/av… 链接。")
    page = parse_qs(parts.query, keep_blank_values=True).get("p", ["1"])
    if len(page) != 1 or not re.fullmatch(r"[1-9][0-9]*", page[0]):
        raise BilibiliError("Bilibili 分 P 参数须为一个正整数，例如 ?p=2。")
    return f"https://www.bilibili.com/video/{match[1]}/?p={page[0]}"


class _ExtractorLog:
    """Captures structured yt-dlp warnings to explain subtitle/access limitations."""

    def __init__(self) -> None:
        self.subtitles_need_login = False
        self.reading_subtitles = False
        self.subtitle_failure: str | None = None
        self.preview_only = False
        self.access_limit: str | None = None

    def debug(self, message: str) -> None:
        if "extracting subtitle info" in message.lower():
            self.reading_subtitles = True

    def warning(self, message: str) -> None:
        text = message.lower()
        if "subtitles are only available when logged in" in text:
            self.subtitles_need_login = True
        if "only the preview will be extracted" in text:
            self.preview_only = True
        if match := re.search(r"http error (403|412|429)\b", text):
            self.access_limit = match[1]

    def error(self, message: str) -> None:
        pass


def _extractor_error(error: Exception, *, downloading_audio: bool = False) -> BilibiliError:
    message = str(error).lower()
    if match := re.search(r"http error (403|412|429)\b", message):
        code = int(match[1])
        return BilibiliError(
            f"Bilibili 限制了当前访问请求（HTTP {code}）。", retryable=code == 429, status=code,
        )
    if any(term in message for term in ("login", "log in", "sign in", "supporter-only", "premium", "members only")):
        return BilibiliError("该 Bilibili 视频需要登录或具备相应观看权限。")
    if "geo" in message and ("restrict" in message or "region" in message):
        return BilibiliError("此 Bilibili 视频在当前地区不可访问。")
    if any(term in message for term in ("http error 404", "deleted", "not found")):
        return BilibiliError("Bilibili 视频或指定分 P 不存在，或已被删除。")
    if any(term in message for term in ("rate limit", "too many requests", "captcha")):
        return BilibiliError("Bilibili 暂时限制了当前访问，请稍后重试。", retryable=True)
    if match := re.search(r"http error (5[0-9]{2})\b", message):
        action = "下载 Bilibili 音轨" if downloading_audio else "读取 Bilibili 视频信息"
        return BilibiliError(f"{action}失败（HTTP {match[1]}），请稍后重试。", retryable=True)
    if isinstance(error, RequestError) or any(term in message for term in (
        "timed out", "timeout", "connection", "unable to download",
    )):
        return BilibiliError("连接 Bilibili 失败或超时，请检查网络后重试。", retryable=True)
    if downloading_audio:
        return BilibiliError("无法取得此 Bilibili 视频的可用音轨。")
    return BilibiliError("无法读取 Bilibili 视频或指定分 P，请检查链接及该视频的公开访问权限。")


class BilibiliVideo:
    """Handle to a resolved Bilibili video within an active YoutubeDL session."""

    def __init__(
        self,
        downloader: YoutubeDL,
        info: dict,
        log: _ExtractorLog,
        directory: Path,
        *,
        authenticated: bool = False,
    ) -> None:
        self._downloader = downloader
        self._info = info
        self._log = log
        self._directory = directory
        self._authenticated = authenticated
        self.title: str = info.get("title") or info.get("id") or "Bilibili 视频"
        try:
            self.duration: float = float(info.get("duration") or 0)
        except (TypeError, ValueError):
            self.duration = 0.0

    @property
    def unavailable_subtitles(self) -> str | None:
        if self._log.subtitles_need_login:
            if self._authenticated:
                return "Bilibili 登录态可能已失效，无法获取该视频字幕。请更新 .env 中的 BILIBILI_SESSDATA 或 Cookie 文件。"
            return "该视频的字幕需要登录。当前应用以访客身份访问 Bilibili。"
        if self._log.subtitle_failure:
            return "Bilibili 字幕获取失败。" + self._log.subtitle_failure
        if self._log.access_limit:
            return f"Bilibili 限制了字幕访问（HTTP {self._log.access_limit}）。"
        return None

    def english_subtitles(self) -> list[Cue]:
        return self.subtitles_for("en")

    def subtitles_for(self, language: Language) -> list[Cue]:
        """Return matching cues, prioritizing manual tracks over AI-generated ones."""
        tracks: list[tuple[bool, dict]] = []
        for kind in ("subtitles", "automatic_captions"):
            for code, entries in (self._info.get(kind) or {}).items():
                lang = code.lower().replace("_", "-")
                automatic = kind == "automatic_captions" or lang.startswith("ai-")
                if matches_language(lang, language):
                    tracks.extend((automatic, entry) for entry in entries if entry.get("ext") == "srt")
        for _, track in sorted(tracks, key=lambda item: item[0]):
            text = track.get("data")
            if not isinstance(text, str) and track.get("url"):
                try:
                    with self._downloader.urlopen(track["url"]) as response:
                        text = response.read(10 * 1024 * 1024).decode("utf-8-sig", errors="replace")
                except RequestError as error:
                    self._log.warning(str(error))
                    continue
            if isinstance(text, str) and (cues := parse_srt(text, language)):
                return cues
        return []

    @property
    def has_audio(self) -> bool:
        formats = self._info.get("formats") or []
        return any(item.get("acodec") != "none" and not item.get("has_drm") for item in formats)

    def _video_format(self) -> dict | None:
        """Choose a readable ~720p video stream for subtitle recognition."""
        formats = [
            item for item in (self._info.get("formats") or [])
            if item.get("vcodec") not in {None, "none"}
            and not item.get("has_drm")
            and isinstance(item.get("url"), str)
            and item["url"].startswith(("http://", "https://"))
        ]
        if not formats:
            return None

        def _score(item: dict) -> tuple[int, int, int]:
            height = item.get("height") or 0
            over_1080 = 1 if height > 1080 else 0
            distance = abs(height - 720) if height > 0 else 10_000
            vcodec = str(item.get("vcodec") or "").lower()
            prefer_h264 = 0 if vcodec.startswith(("avc", "h264")) else 1
            return (over_1080, distance, prefer_h264)

        return min(formats, key=_score)

    def video_stream_source(self) -> tuple[str, dict[str, str]] | None:
        chosen = self._video_format()
        if chosen is None:
            return None
        headers: dict[str, str] = {}
        for source_headers in (self._info.get("http_headers"), chosen.get("http_headers")):
            if isinstance(source_headers, dict):
                for key, value in source_headers.items():
                    if isinstance(key, str) and isinstance(value, str):
                        headers[key] = value
        headers.setdefault("Referer", "https://www.bilibili.com/")
        headers.setdefault("User-Agent", "Mozilla/5.0")
        return chosen["url"], headers

    def download_video(self) -> Path:
        """Cache the selected video stream for repeated local frame extraction."""
        chosen = self._video_format()
        if chosen is None or not chosen.get("format_id"):
            raise BilibiliError("没有可下载的画面字幕视频轨。")

        downloader = self._downloader
        original_selector = downloader.format_selector
        original_template = downloader.params.get("outtmpl")
        original_subtitles = downloader.params.get("writesubtitles")
        try:
            downloader.format_selector = downloader.build_format_selector(chosen["format_id"])
            downloader.params["outtmpl"] = {"default": str(self._directory / "bilibili-picture.%(ext)s")}
            downloader.params["writesubtitles"] = False
            info = downloader.process_ie_result(copy.deepcopy(self._info), download=True)
        except (DownloadError, RequestError) as error:
            raise BilibiliError("无法缓存 Bilibili 视频画面。", retryable=True) from error
        finally:
            downloader.format_selector = original_selector
            downloader.params["outtmpl"] = original_template
            downloader.params["writesubtitles"] = original_subtitles
        for item in info.get("requested_downloads", []):
            if filepath := item.get("filepath"):
                path = Path(filepath).resolve()
                if path.parent == self._directory.resolve() and path.is_file():
                    return path
        raise BilibiliError("Bilibili 视频画面缓存未生成文件。", retryable=True)

    def download_audio(self) -> Path:
        """Download the best public audio stream into the job's working directory."""
        self._downloader.params["writesubtitles"] = False
        try:
            info = self._downloader.process_ie_result(self._info, download=True)
        except (DownloadError, RequestError) as error:
            raise _extractor_error(error, downloading_audio=True) from error
        for item in info.get("requested_downloads", []):
            if filepath := item.get("filepath"):
                path = Path(filepath).resolve()
                if path.parent == self._directory.resolve() and path.is_file():
                    return path
        raise BilibiliError("Bilibili 音轨下载未生成可读取的文件。", retryable=True)


def _session_is_expired(downloader: YoutubeDL) -> bool:
    """Check the configured session without logging account data."""
    try:
        with downloader.urlopen("https://api.bilibili.com/x/web-interface/nav") as response:
            data = json.loads(response.read(64 * 1024))
    except (RequestError, OSError, ValueError, TypeError):
        return False
    return isinstance(data, dict) and data.get("code") == -101


def _extract_video(downloader: YoutubeDL, url: str, log: _ExtractorLog, *, authenticated: bool) -> dict:
    for subtitles in (True, False):
        downloader.params["writesubtitles"] = subtitles
        log.reading_subtitles = False
        try:
            return downloader.extract_info(url, download=False, ie_key="BiliBili", process=False)
        except (DownloadError, RequestError) as error:
            failure = _extractor_error(error)
            if not (subtitles and log.reading_subtitles):
                if failure.status == 412:
                    message = "Bilibili 拒绝读取视频信息（HTTP 412）。"
                    if authenticated and _session_is_expired(downloader):
                        invalidate_bilibili_auth_status()
                        message += "服务器配置的 Bilibili 登录态已失效，请重新登录并更新应用的登录配置后重试。"
                    else:
                        message += "可以稍后重试，或改用本地视频上传。"
                    raise BilibiliError(message, status=412) from error
                raise failure from error
            log.subtitle_failure = str(failure)
    raise BilibiliError("无法读取 Bilibili 视频信息。")


@contextmanager
def open_bilibili(
    url: str,
    directory: Path,
    ffmpeg: str,
    *,
    project_dir: Path | None = None,
) -> Iterator[BilibiliVideo]:
    """Open a public Bilibili video and yield a BilibiliVideo handle."""
    log = _ExtractorLog()
    options: dict = {
        "allowed_extractors": ["BiliBili"],
        "noplaylist": True,
        "writesubtitles": True,
        "format": "bestaudio/best",
        "outtmpl": str(directory / "bilibili.%(ext)s"),
        "ffmpeg_location": str(Path(ffmpeg).parent),
        "cachedir": False,
        "quiet": True,
        "noprogress": True,
        "logger": log,
        "socket_timeout": 15,
        # Force HTTP Range requests so Bilibili CDNs (e.g. mirrorcosov) do not reject
        # plain GET downloads with HTTP 567.
        "http_chunk_size": 10 * 1024 * 1024,
        "retries": 2,
        "extractor_retries": 0,
        "fragment_retries": 2,
        "skip_unavailable_fragments": False,
    }
    if is_bilibili_direct_proxy():
        options["proxy"] = ""
    cookiefile = _build_cookiefile(project_dir)
    if cookiefile is not None:
        options["cookiefile"] = cookiefile
    with YoutubeDL(options) as downloader:
        info = _extract_video(downloader, url, log, authenticated=cookiefile is not None)
        if not info or (info.get("_type") or "video") != "video":
            raise BilibiliError("请使用普通公开视频或指定分 P 的链接。此链接没有返回单个视频。")
        if log.preview_only or info.get("availability") in {"private", "needs_auth", "subscriber_only", "premium_only"}:
            raise BilibiliError("该 Bilibili 视频的完整内容需要登录或具备相应观看权限。")
        yield BilibiliVideo(downloader, info, log, directory, authenticated=cookiefile is not None)
