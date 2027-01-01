import asyncio
import io
import subprocess
import unittest
import wave
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

import httpx

from anki_app.audio_cache import narration_clip
from anki_app.deepseek import SpeechError
from anki_app.main import PROJECT_DIR, app
from anki_app.narration import narration_plan
from anki_app.narration_access import COOKIE_NAME
from anki_app.subtitle_library import SubtitleLibrary
from anki_app.video_media import MediaTools


class NarrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.library = SubtitleLibrary(self.folder / "subtitles.sqlite3")
        self.enterContext(patch("anki_app.main.subtitle_library", self.library))
        self.tools = self.enterContext(patch("anki_app.main.video_jobs.media_tools"))
        self.tools.return_value.ffmpeg = "ffmpeg"
        self.record = self.enterContext(patch("anki_app.narration.narration_clip", return_value=b"test clip"))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")
        self.addAsyncCleanup(self.client.aclose)
        self.create("# Lesson\n\nA **short** [story](https://example.com). [Music]")

    def create(self, text, language="en"):
        saved = self.library.append_document(language, text, source="paste", title="Test", identifier=None)
        self.identifier = saved["id"]
        self.document = "/api/video/library/" + self.identifier
        self.url = self.document + "/narration"
        self.revision = {"expected_saved_at": saved["saved_at"]}

    async def generate(self, voice="stella", index=0):
        return await self.client.post(self.url, json={**self.revision, "voice_id": voice, "index": index})

    def test_text_and_chunk_boundaries(self):
        _, parts = narration_plan("## **Title**\n\nFirst line.\n\n![cover](image.png)\n\n~~~\ncode\n~~~", "en")
        self.assertEqual(parts, ("Title\nFirst line.",))
        for text, language, limit in [
            ("Dr. Smith asked a question. " * 15 + "x" * 500, "en", 220),
            ("晴れです。雨の日もあります。" * 40, "ja", 80),
        ]:
            _, parts = narration_plan(text, language)
            self.assertGreater(len(parts), 1)
            self.assertTrue(all(0 < len(part) <= limit for part in parts))
            self.assertEqual("".join(parts).replace(" ", ""), text.replace(" ", ""))
        self.assertEqual(narration_plan("**今日**[きょう]です。", "ja")[1], ("きょうです。",))

    async def test_generate_reopen_seek_and_delete_one_voice(self):
        original = self.library.get(self.identifier)
        page = await self.client.get("/video", params={"saved": self.identifier})
        self.assertIn('id="narration-player"', page.text)
        self.assertRegex(page.text, r'id="narration-player"[^>]+preload="none"')
        self.assertIn("删除音频", page.text)
        self.assertFalse((await self.client.get(self.url, params=self.revision)).json()["voices"]["tide"]["ready"])
        self.record.assert_not_called()
        version = (await self.generate("tide")).json()["version"]
        self.record.assert_called_once_with("Lesson\nA short story.", "en", "tide", "ffmpeg")
        await self.generate("tide")
        self.assertEqual(self.record.call_count, 1)
        await self.generate()
        self.tools.return_value = None
        with patch("anki_app.main.subtitle_library", SubtitleLibrary(self.library.path)):
            status = (await self.client.get(self.url, params=self.revision)).json()
            self.assertTrue(all(item["ready"] for item in status["voices"].values()))
            url = f"{self.url}/tide/{version}.mp3"
            audio = await self.client.get(url, headers={"Range": "bytes=1-3"})
            self.assertEqual((audio.status_code, audio.content), (206, b"est"))
            self.assertEqual(audio.headers["content-type"], "audio/mpeg")
            deleted = await self.client.delete(self.url + "/tide", params=self.revision)
            self.assertFalse(deleted.json()["voices"]["tide"]["ready"])
            self.assertEqual((await self.client.get(url)).status_code, 404)
            self.assertEqual((await self.client.get(f"{self.url}/stella/{version}.mp3")).content, b"test clip")
        self.assertEqual(self.library.get(self.identifier), original)
        await self.client.delete(self.document)
        self.assertFalse(list(self.folder.rglob("*.mp3")))
        self.assertEqual((await self.generate()).status_code, 404)

    async def test_browser_stream_requires_a_current_grant_for_the_exact_audio(self):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://localhost") as browser:
            response = await browser.post(self.url, json={**self.revision, "voice_id": "stella", "index": 0})
            self.assertEqual(response.status_code, 200, response.text)
            media_url = response.json()["playback_urls"]["stella"]
            cookie = response.headers["set-cookie"]
            self.assertIn(f"Path={media_url}", cookie)
            self.assertIn("HttpOnly", cookie)
            self.assertIn("Secure", cookie)
            self.assertIn("SameSite=strict", cookie)
            self.assertEqual((await self.client.get(media_url)).status_code, 403)
            self.assertEqual((await browser.head(media_url)).status_code, 200)
            part = await browser.get(media_url, headers={"Range": "bytes=1-3"})
            self.assertEqual((part.status_code, part.content), (206, b"est"))
            with patch("anki_app.narration_access.time", return_value=10**10):
                self.assertEqual((await browser.get(media_url)).status_code, 403)
            value = browser.cookies.get(COOKIE_NAME)
            forged = {"Cookie": f"{COOKIE_NAME}={value}"}
            other_voice = media_url.replace("/stella/", "/tide/")
            self.assertEqual((await self.client.get(other_voice, headers=forged)).status_code, 403)
            self.assertEqual((await browser.delete(self.url + "/stella", params=self.revision)).status_code, 200)
            self.assertEqual((await browser.get(media_url)).status_code, 404)

    async def test_marks_preserve_audio_append_invalidates_and_stale_requests_fail(self):
        version = (await self.generate()).json()["version"]
        url = f"{self.url}/stella/{version}.mp3"
        edited = await self.client.put(self.document, json={**self.revision, "reading": "# Lesson\n\nA short **story**."})
        self.assertEqual(edited.status_code, 200)
        self.assertEqual((await self.client.get(url)).status_code, 200)
        self.assertEqual((await self.generate()).status_code, 409)
        self.assertEqual((await self.client.delete(self.url + "/stella", params=self.revision)).status_code, 409)
        await self.client.post("/api/library/documents", json={
            "identifier": self.identifier, "language": "en", "markdown": "New sentence.",
        })
        self.assertEqual((await self.client.get(url)).status_code, 404)
        self.assertFalse(list(self.folder.rglob("*.mp3")))

    async def test_no_publication_after_edit_during_synthesis(self):
        def edit(*args):
            self.library.save(self.identifier, "Different text.", None)
            return b"stale"

        self.record.side_effect = edit
        self.assertEqual((await self.generate()).status_code, 409)
        self.assertFalse(list(self.folder.rglob("*.mp3")))

    async def test_japanese_readings_and_paragraph_boundaries(self):
        self.create("**今日**は晴れです。\n\n明日[あした]も。", "ja")
        self.record.side_effect = narration_clip
        with patch("anki_app.audio_cache._generate_clip", return_value=b"clip") as speak:
            self.assertEqual((await self.generate()).status_code, 200)
            speak.assert_called_once_with("きょうははれです。\nあしたも。", "stella", "ffmpeg", None)

    async def test_concurrent_generation_cannot_duplicate_or_delete_active_clip(self):
        started, resume = Event(), Event()

        def slow_recording(*args):
            started.set()
            resume.wait(5)
            return b"clip"

        self.record.side_effect = slow_recording
        first = asyncio.create_task(self.generate())
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            self.assertEqual((await self.generate()).status_code, 409)
            self.assertEqual((await self.client.delete(self.url + "/stella", params=self.revision)).status_code, 409)
        finally:
            resume.set()
            response = await first
        self.assertTrue(response.json()["voices"]["stella"]["ready"])
        self.record.assert_called_once()

    async def test_no_content_invalid_voice_and_missing_ffmpeg(self):
        self.assertEqual((await self.generate("invalid")).status_code, 422)
        self.tools.return_value = None
        self.assertEqual((await self.generate()).status_code, 503)
        self.create("---\n\n[Music]")
        self.assertEqual((await self.generate()).status_code, 400)
        self.record.assert_not_called()

    async def test_partial_audio_can_be_removed(self):
        self.create("A longer sentence. " * 20)
        self.record.side_effect = [b"first", SpeechError("合成失败")]
        result = (await self.generate()).json()
        self.assertEqual(result["voices"]["stella"], {"completed": 1, "ready": False})
        self.assertIn((await self.generate(index=1)).status_code, (502, 503))
        self.assertEqual((await self.client.get(f"{self.url}/stella/{result['version']}.mp3")).status_code, 404)
        deleted = await self.client.delete(self.url + "/stella", params=self.revision)
        self.assertEqual(deleted.json()["voices"]["stella"]["completed"], 0)
        self.assertFalse(list(self.folder.rglob("*.mp3")))

    async def test_real_mp3_assembly_after_interruption(self):
        tools = MediaTools.discover(PROJECT_DIR)
        if not tools:
            self.skipTest("FFmpeg unavailable")
        self.tools.return_value = tools
        self.create("This is a sentence. " * 18)
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as stream:
            stream.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            stream.writeframes((b"\x00\x10" * 20 + b"\x00\xf0" * 20) * 400)
        wav = buffer.getvalue()
        self.record.side_effect = narration_clip
        with patch("anki_app.audio_cache.synthesize_speech", side_effect=[wav, SpeechError("失败"), wav]) as speak:
            self.assertEqual((await self.generate()).json()["total"], 2)
            self.assertIn((await self.generate(index=1)).status_code, (502, 503))
            self.assertEqual((await self.generate()).json()["voices"]["stella"]["completed"], 1)
            result = (await self.generate(index=1)).json()
            self.assertTrue(result["voices"]["stella"]["ready"])
            self.assertEqual(speak.call_count, 3)
        path, = self.folder.rglob("*.mp3")
        duration = subprocess.check_output([
            tools.ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path),
        ])
        self.assertAlmostEqual(float(duration), 2, delta=.25)
