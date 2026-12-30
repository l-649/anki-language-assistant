import asyncio
import os
import unittest
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import httpx
from yt_dlp.utils import DownloadError

from anki_app.bilibili import (
    BilibiliError,
    BilibiliVideo,
    bilibili_auth_status,
    has_bilibili_auth,
    invalidate_bilibili_auth_status,
    normalize_bilibili_url,
    open_bilibili,
)
from anki_app.deepseek import SpeechError
from anki_app.main import PROJECT_DIR, app
from anki_app.video_jobs import VideoJobs
from anki_app.video_markdown import Cue
from anki_app.video_media import MediaTools, Stream, Video
from tests.audio_fixtures import TONE, write_pcm


LINK = "https://www.bilibili.com/video/BV1jJStYBEZo/"
SUBTITLE = "1\n00:00:01,325 --> 00:00:03,420\nAn English subtitle.\n"


class BilibiliAdapterTests(unittest.TestCase):
    def test_normalizes_share_parameters_and_defaults_to_first_part(self):
        self.assertEqual(normalize_bilibili_url(LINK + "?share_source=copy#mark"), LINK + "?p=1")
        self.assertEqual(normalize_bilibili_url(LINK + "?p=2&share_source=copy"), LINK + "?p=2")
        for url in (LINK + "?p=0", LINK + "?p=1&p=2", "https://example.org/video/BV1jJStYBEZo/"):
            with self.subTest(url=url), self.assertRaises(BilibiliError):
                normalize_bilibili_url(url)

    @patch("anki_app.bilibili.YoutubeDL")
    def test_direct_proxy_option_only_when_configured(self, construct):
        downloader = construct.return_value.__enter__.return_value
        downloader.params = {}
        downloader.extract_info.return_value = {"title": "Example"}
        with TemporaryDirectory() as directory:
            for setting in ("", "direct"):
                with self.subTest(setting=setting), patch.dict(os.environ, {"BILIBILI_PROXY": setting}):
                    with open_bilibili(LINK + "?p=1", Path(directory), "ffmpeg"):
                        options = construct.call_args.args[0]
                        if setting:
                            self.assertEqual(options["proxy"], "")
                        else:
                            self.assertNotIn("proxy", options)

    @patch("anki_app.bilibili.YoutubeDL")
    def test_requests_subtitles_and_selects_manual_english_before_automatic(self, construct):
        downloader = construct.return_value.__enter__.return_value
        downloader.extract_info.return_value = {
            "title": "Example",
            "subtitles": {
                "danmaku": [{"ext": "xml", "data": SUBTITLE}],
                "zh-Hans": [{"ext": "srt", "data": SUBTITLE.replace("An English subtitle.", "中文")}],
                "ai-en": [{"ext": "srt", "data": SUBTITLE.replace("An English subtitle.", "Automatic.")}],
                "en-US": [{"ext": "srt", "data": SUBTITLE}],
            },
        }
        with TemporaryDirectory() as directory, open_bilibili(LINK + "?p=2", Path(directory), "ffmpeg") as video:
            self.assertEqual(video.english_subtitles(), [Cue(1325, 3420, "An English subtitle.")])
        self.assertTrue(construct.call_args.args[0]["writesubtitles"])
        self.assertTrue(construct.call_args.args[0]["noplaylist"])
        self.assertGreater(construct.call_args.args[0].get("http_chunk_size", 0), 0)
        downloader.extract_info.assert_called_once_with(LINK + "?p=2", download=False, ie_key="BiliBili", process=False)
        downloader.process_ie_result.assert_not_called()

    @patch("anki_app.bilibili.YoutubeDL")
    def test_reports_platform_access_limit(self, construct):
        downloader = construct.return_value.__enter__.return_value
        downloader.extract_info.side_effect = DownloadError("Unable to download webpage: HTTP Error 412")
        with TemporaryDirectory() as directory, patch.dict(
            os.environ, {"BILIBILI_SESSDATA": "", "BILIBILI_COOKIES_FILE": ""}
        ), self.assertRaisesRegex(BilibiliError, r"拒绝读取视频信息.*HTTP 412"):
            with open_bilibili(LINK + "?p=1", Path(directory), "ffmpeg"):
                self.fail("Restricted media must not be processed")
        downloader.extract_info.assert_called_once()
        downloader.urlopen.assert_not_called()

    @patch("anki_app.bilibili.YoutubeDL")
    def test_reports_expired_session_when_bilibili_confirms_login_failure(self, construct):
        downloader = construct.return_value.__enter__.return_value
        downloader.extract_info.side_effect = DownloadError("Unable to download webpage: HTTP Error 412")
        response = downloader.urlopen.return_value.__enter__.return_value
        with TemporaryDirectory() as directory, patch.dict(
            os.environ, {"BILIBILI_SESSDATA": "configured", "BILIBILI_COOKIES_FILE": ""}
        ):
            for code, message in [(-101, "登录态已失效"), (0, "改用本地视频上传")]:
                with self.subTest(code=code):
                    response.read.return_value = f'{{"code": {code}}}'.encode()
                    with self.assertRaisesRegex(BilibiliError, message) as rejected:
                        with open_bilibili(LINK + "?p=1", Path(directory), "ffmpeg"):
                            self.fail("Unresolved media must not be processed")
                    self.assertEqual(rejected.exception.status, 412)
                    self.assertFalse(rejected.exception.retryable)

    @patch("anki_app.bilibili.YoutubeDL")
    def test_distinguishes_audio_download_error_from_subtitle_login(self, construct):
        downloader = construct.return_value.__enter__.return_value
        downloader.params = {}

        def extract(*args, **kwargs):
            construct.call_args.args[0]["logger"].warning("Subtitles are only available when logged in.")
            return {"title": "Example", "formats": [{"vcodec": "none", "acodec": "aac"}]}

        downloader.extract_info.side_effect = extract
        downloader.process_ie_result.side_effect = DownloadError("HTTP Error 567")
        with TemporaryDirectory() as directory, patch.dict(
            os.environ, {"BILIBILI_SESSDATA": "", "BILIBILI_COOKIES_FILE": ""}
        ), open_bilibili(LINK + "?p=1", Path(directory), "ffmpeg") as video:
            self.assertIn("访客身份", video.unavailable_subtitles)
            with self.assertRaisesRegex(BilibiliError, "下载 Bilibili 音轨失败.*HTTP 567") as result:
                video.download_audio()
        self.assertTrue(result.exception.retryable)

    @patch("anki_app.bilibili.YoutubeDL")
    def test_uses_sessdata_or_cookiefile_when_configured(self, construct):
        downloader = construct.return_value.__enter__.return_value
        downloader.params = {}

        def extract(*args, **kwargs):
            construct.call_args.args[0]["logger"].warning("Subtitles are only available when logged in.")
            return {"title": "Example", "formats": [{"vcodec": "none", "acodec": "aac"}]}

        downloader.extract_info.side_effect = extract
        with TemporaryDirectory() as directory:
            with patch.dict(os.environ, {"BILIBILI_SESSDATA": "SESSDATA=abc%2C123; Path=/", "BILIBILI_COOKIES_FILE": ""}):
                self.assertTrue(has_bilibili_auth(Path(directory)))
                with open_bilibili(LINK + "?p=1", Path(directory), "ffmpeg", project_dir=Path(directory)) as video:
                    cookiefile = construct.call_args.args[0]["cookiefile"]
                    self.assertIn(".bilibili.com\tTRUE\t/\tTRUE\t0\tSESSDATA\tabc%2C123", cookiefile.getvalue())
                    self.assertIn("登录态可能已失效", video.unavailable_subtitles)

            cookie_path = Path(directory) / "bilibili_cookies.txt"
            cookie_path.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
            with patch.dict(os.environ, {"BILIBILI_SESSDATA": "", "BILIBILI_COOKIES_FILE": "bilibili_cookies.txt"}):
                self.assertTrue(has_bilibili_auth(Path(directory)))
                with open_bilibili(LINK + "?p=1", Path(directory), "ffmpeg", project_dir=Path(directory)):
                    self.assertEqual(construct.call_args.args[0]["cookiefile"], str(cookie_path))

            with patch.dict(os.environ, {"BILIBILI_SESSDATA": "", "BILIBILI_COOKIES_FILE": ""}):
                self.assertFalse(has_bilibili_auth(Path(directory)))
                with open_bilibili(LINK + "?p=1", Path(directory), "ffmpeg", project_dir=Path(directory)):
                    self.assertNotIn("cookiefile", construct.call_args.args[0])

    @patch("anki_app.bilibili.YoutubeDL")
    def test_keeps_public_audio_when_subtitle_endpoint_fails(self, construct):
        downloader = construct.return_value.__enter__.return_value
        downloader.params = {}

        def extract(*args, **kwargs):
            if downloader.params["writesubtitles"]:
                construct.call_args.args[0]["logger"].debug("[BiliBili] Extracting subtitle info 1")
                raise DownloadError("Unable to download JSON metadata: HTTP Error 412")
            return {"title": "Example", "formats": [{"vcodec": "none", "acodec": "aac"}]}

        downloader.extract_info.side_effect = extract
        with TemporaryDirectory() as directory, open_bilibili(LINK + "?p=1", Path(directory), "ffmpeg") as video:
            self.assertTrue(video.has_audio)
            self.assertIn("HTTP 412", video.unavailable_subtitles)
        self.assertEqual(downloader.extract_info.call_count, 2)

    @patch("anki_app.bilibili.YoutubeDL")
    def test_bilibili_auth_status_checks_valid_expired_unconfigured_and_caches(self, construct):
        invalidate_bilibili_auth_status()
        with TemporaryDirectory() as directory:
            with patch.dict(os.environ, {"BILIBILI_SESSDATA": "", "BILIBILI_COOKIES_FILE": ""}):
                status = bilibili_auth_status(Path(directory))
                self.assertEqual(status["state"], "unconfigured")
                self.assertFalse(status["configured"])
                construct.assert_not_called()

            cookies = Path(directory) / "bilibili_cookies.txt"
            cookies.write_text("# Netscape HTTP Cookie File\n.bilibili.com\tTRUE\t/\tTRUE\t0\tSESSDATA\tabc\n", encoding="utf-8")
            downloader = construct.return_value.__enter__.return_value
            downloader.urlopen.return_value.__enter__.return_value.read.return_value = b'{"code": 0, "data": {"isLogin": true}}'

            with patch.dict(os.environ, {"BILIBILI_SESSDATA": "", "BILIBILI_COOKIES_FILE": "bilibili_cookies.txt"}):
                first = bilibili_auth_status(Path(directory))
                second = bilibili_auth_status(Path(directory))
                self.assertEqual(first["state"], "valid")
                self.assertTrue(first["valid"])
                self.assertEqual(first["source"], "cookies_file")
                self.assertEqual(second, first)
                self.assertEqual(construct.call_count, 1)

                downloader.urlopen.return_value.__enter__.return_value.read.return_value = b'{"code": -101, "message": "not logged in"}'
                refreshed = bilibili_auth_status(Path(directory), force=True)
                self.assertEqual(refreshed["state"], "expired")
                self.assertFalse(refreshed["valid"])
                self.assertIn("过期", refreshed["message"])
                self.assertEqual(construct.call_count, 2)

                downloader.urlopen.side_effect = OSError("network down")
                unknown = bilibili_auth_status(Path(directory), force=True)
                self.assertEqual(unknown["state"], "unknown")
                self.assertIsNone(unknown["valid"])
        invalidate_bilibili_auth_status()


class BilibiliJobTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tools = Mock(spec=MediaTools, ffmpeg="ffmpeg")
        self.tools.extract_subtitle_sheets.return_value = []
        self.jobs = VideoJobs(PROJECT_DIR)
        self.jobs.tools = self.tools
        self.enterContext(patch("anki_app.main.video_jobs", self.jobs))
        self.addCleanup(self.jobs._worker.shutdown)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")
        self.addAsyncCleanup(self.client.aclose)

    async def submit(self, suffix=""):
        response = await self.client.post("/api/video/jobs/bilibili", json={"url": LINK + suffix})
        self.assertEqual(response.status_code, 202, response.text)
        return "/api/video/jobs/" + response.json()["id"]

    async def settle(self, url):
        async with asyncio.timeout(5):
            while True:
                response = await self.client.get(url)
                response.raise_for_status()
                snapshot = response.json()
                if snapshot["state"] in {"ready", "failed"}:
                    return snapshot
                await asyncio.sleep(.03)

    @patch("anki_app.video_jobs.open_bilibili")
    async def test_preserves_public_caption_timestamps_without_downloading_media(self, open_video):
        video = open_video.return_value.__enter__.return_value
        video.title = "Sample | Part 2"
        video.english_subtitles.return_value = [Cue(1325, 3420, "An English subtitle.")]
        url = await self.submit("?p=2")
        result = await self.settle(url)
        self.assertEqual(result["source"], "bilibili_subtitles")
        self.assertIn("00:00:01.325 → 00:00:03.420", result["documents"]["subtitles"])
        self.assertEqual(open_video.call_args.args[0], LINK + "?p=2")
        video.download_audio.assert_not_called()
        self.tools.extract_audio.assert_not_called()
        download = await self.client.get(url + "/download", params={"version": "reading"})
        self.assertEqual(download.text, result["documents"]["reading"])

    @patch("anki_app.video_jobs.api_key", return_value="test")
    @patch("anki_app.video_jobs.transcribe_audio")
    async def test_uses_audio_when_subtitles_require_login_and_reuses_download_on_retry(self, transcribe, _):
        video = Mock(spec=BilibiliVideo)
        video.title = "Public audio"
        video.english_subtitles.return_value = []
        video.has_audio = True
        video.unavailable_subtitles = "该视频的字幕需要登录才能获取。"

        @contextmanager
        def fake_open(link, directory, ffmpeg):
            audio = directory / "bilibili.m4a"
            audio.touch()
            video.download_audio.return_value = audio
            yield video

        def convert(_, file, stream, duration):
            write_pcm(file, TONE)

        self.tools.probe.return_value = Video((), Stream(0, "eng", "", True), 1)
        self.tools.extract_audio.side_effect = convert
        transcribe.side_effect = [SpeechError("测试超时", retryable=True), "An English transcript."]
        with patch("anki_app.video_jobs.open_bilibili", side_effect=fake_open) as open_video:
            url = await self.submit()
            failed = await self.settle(url)
            self.assertTrue(failed["retryable"])
            retry = await self.client.post(url + "/retry")
            self.assertEqual(retry.status_code, 202)
            result = await self.settle(url)
            self.assertEqual(result["source"], "asr")
            self.assertIn("需要登录", result["notice"])
            self.assertIn("An English transcript.", result["documents"]["reading"])
            self.assertEqual(open_video.call_count, 1)
        video.download_audio.assert_called_once()
        self.assertEqual(self.tools.probe.call_args.kwargs, {"require_video": False})

    async def test_bilibili_auth_status_endpoint_and_video_page_indicator(self):
        with patch("anki_app.main.bilibili_auth_status", return_value={
            "state": "expired",
            "configured": True,
            "valid": False,
            "source": "cookies_file",
            "message": "Bilibili Cookie 已过期。",
        }) as check:
            response = await self.client.get("/api/bilibili/auth-status", params={"refresh": "1"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers.get("cache-control"), "no-store")
            self.assertEqual(response.json()["state"], "expired")
            self.assertTrue(check.call_args.kwargs["force"])

        with patch("anki_app.main.has_bilibili_auth", return_value=True):
            page = await self.client.get("/video")
            self.assertEqual(page.status_code, 200)
            self.assertIn('id="bilibili-auth-status"', page.text)
            self.assertIn('id="bilibili-auth-refresh"', page.text)


if __name__ == "__main__":
    unittest.main()
