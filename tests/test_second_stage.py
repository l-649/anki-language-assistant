import asyncio
import os
import unittest
import wave
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock
from unittest.mock import Mock, patch

import httpx

from anki_app.deepseek import SpeechError, transcribe_audio
from anki_app.main import PROJECT_DIR, app
from anki_app.video_jobs import VideoJobs
from anki_app.video_media import MediaTools, Stream, Video
from tests.audio_fixtures import TONE, write_pcm


SRT = """1
00:00:01,325 --> 00:00:03,420
We said <i>good morning</i>
as the rain stopped.

2
00:00:06,010 --> 00:00:08,250
The umbrellas were dry.
"""


class VideoJobTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tools = Mock(spec=MediaTools)
        self.tools.extract_subtitle_sheets.return_value = []
        self.jobs = VideoJobs(PROJECT_DIR)
        self.jobs.tools = self.tools
        self.enterContext(patch("anki_app.main.video_jobs", self.jobs))
        self.addCleanup(self.jobs._worker.shutdown)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")
        self.addAsyncCleanup(self.client.aclose)

    async def upload(self):
        response = await self.client.post("/api/video/jobs", files={"video": ("测试视频.mkv", b"video")})
        self.assertEqual(response.status_code, 202, response.text)
        identifier = response.json()["id"]
        return "/api/video/jobs/" + identifier

    async def settle(self, url):
        async with asyncio.timeout(5):
            while True:
                response = await self.client.get(url)
                response.raise_for_status()
                snapshot = response.json()
                if snapshot["state"] in {"ready", "failed", "selecting", "paused"}:
                    return snapshot
                await asyncio.sleep(.03)

    @patch("anki_app.video_jobs.transcribe_audio")
    async def test_prioritizes_english_subtitles_and_preserves_times(self, transcribe):
        audio = Stream(0, "eng", "", True)
        foreign = Stream(1, "zho", "", True)
        english = Stream(2, "en-gb", "", False)
        self.tools.probe.return_value = Video((foreign, english), audio, 9)
        self.tools.extract_subtitles.return_value = SRT
        url = await self.upload()
        result = await self.settle(url)
        self.assertEqual(result["source"], "subtitles")
        self.assertEqual(self.tools.extract_subtitles.call_args.args[1], english)
        transcribe.assert_not_called()
        self.assertIn("00:00:01.325 → 00:00:03.420", result["documents"]["subtitles"])
        self.assertIn("We said good morning as the rain stopped.\n\nThe umbrellas were dry.", result["documents"]["reading"])
        response = await self.client.get(url + "/download", params={"version": "subtitles"})
        self.assertEqual(response.text, result["documents"]["subtitles"])
        self.assertIn(".md", response.headers["content-disposition"])

    async def test_unlabelled_track_requires_selection_and_shows_sample(self):
        self.tools.probe.return_value = Video((Stream(4, "und", "", False),), None, 9)
        self.tools.extract_subtitles.return_value = SRT
        url = await self.upload()
        result = await self.settle(url)
        self.assertEqual(result["state"], "selecting")
        self.assertIn("We said good morning", result["tracks"][0]["sample"])
        rejected = await self.client.post(url + "/track", json={"index": 3})
        self.assertEqual(rejected.status_code, 409)
        response = await self.client.post(url + "/track", json={"index": 4})
        self.assertEqual(response.status_code, 202)
        self.assertEqual((await self.settle(url))["source"], "subtitles")

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.video_jobs.transcribe_audio")
    async def test_retry_keeps_completed_chunks_and_resumes_at_failed_chunk(self, transcribe):
        self.tools.probe.return_value = Video((), Stream(1, "eng", "", True), 40)

        def extract(_, output, stream, duration):
            write_pcm(output, TONE * 40)

        attempts = []

        def verify_clip(path):
            with wave.open(str(path), "rb") as wav:
                self.assertEqual(wav.getnframes() / wav.getframerate(), 20.5)
            index = int(path.parent.name.split("_")[1])
            attempts.append(index)
            if index == 0:
                return "At the beginning of our walk we said good morning again"
            if attempts.count(1) == 1:
                raise SpeechError("模拟超时", retryable=True)
            return "Good morning again, then we went home to prepare for dinner."

        self.tools.extract_audio.side_effect = extract
        transcribe.side_effect = verify_clip
        url = await self.upload()
        failed = await self.settle(url)
        self.assertEqual((failed["state"], failed["completed"], failed["total"]), ("failed", 1, 2))
        self.assertTrue(failed["retryable"])
        retry = await self.client.post(url + "/retry")
        self.assertEqual(retry.status_code, 202)
        done = await self.settle(url)
        self.assertEqual((done["source"], done["completed"]), ("asr", 2))
        self.assertCountEqual(attempts, [0, 1, 1])
        self.tools.extract_audio.assert_called_once()
        self.assertEqual(done["documents"]["reading"].lower().count("good morning again"), 1)
        self.assertIn("00:00:20.000 → 00:00:40.000", done["documents"]["subtitles"])

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.video_jobs.transcribe_audio")
    async def test_retry_fills_earlier_hole_without_resending_later_success(self, transcribe):
        self.tools.probe.return_value = Video((), Stream(1, "eng", "", True), 40)
        self.tools.extract_audio.side_effect = lambda _, out, *a: write_pcm(out, TONE * 40)
        attempts = []

        def recognize(path):
            index = int(path.parent.name.split("_")[1])
            attempts.append(index)
            if index == 0 and attempts.count(0) == 1:
                raise SpeechError("模拟超时", retryable=True)
            return f"Section {index}. The train from London has just arrived on platform three."

        transcribe.side_effect = recognize
        url = await self.upload()
        failed = await self.settle(url)
        self.assertEqual((failed["state"], failed["completed"]), ("failed", 1))
        retry = await self.client.post(url + "/retry")
        self.assertEqual(retry.status_code, 202)
        done = await self.settle(url)
        self.assertEqual(done["state"], "ready")
        reading = done["documents"]["reading"]
        self.assertLess(reading.index("Section 0"), reading.index("Section 1"))
        self.assertCountEqual(attempts, [0, 0, 1])
        self.tools.extract_audio.assert_called_once()

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.video_jobs.transcribe_audio")
    async def test_pause_drains_running_segments_and_resumes_only_remaining(self, transcribe):
        self.tools.probe.return_value = Video((), Stream(1, "eng", "", True), 80)
        self.tools.extract_audio.side_effect = lambda _, out, *a: write_pcm(out, TONE * 80)
        both_running = Event()
        release = Event()
        calls = []
        calls_lock = Lock()

        def recognize(path):
            index = int(path.parent.name.split("_")[1])
            with calls_lock:
                calls.append(index)
                if len(calls) == 2:
                    both_running.set()
            if not release.wait(5):
                raise AssertionError("recognition was not released")
            return f"Segment {index}. The train arrived on time at the busy station."

        transcribe.side_effect = recognize
        try:
            url = await self.upload()
            self.assertTrue(await asyncio.to_thread(both_running.wait, 3))
            response = await self.client.post(url + "/pause")
            self.assertEqual(response.status_code, 202)
            self.assertEqual(response.json()["state"], "pausing")
            self.assertEqual(response.json()["paused_stage"], "transcribing")
            self.assertEqual((await self.client.post(url + "/resume")).status_code, 409)
            release.set()
            paused = await self.settle(url)
            self.assertEqual((paused["state"], paused["completed"]), ("paused", 2))
            self.assertGreater(paused["total"], 2)
            await asyncio.sleep(.08)
            self.assertCountEqual(calls, [0, 1])
            self.assertEqual((await self.client.post(url + "/pause")).json()["state"], "paused")
            self.assertEqual((await self.client.post(url + "/retry")).status_code, 409)
            resumed = await self.client.post(url + "/resume")
            self.assertEqual(resumed.status_code, 202)
            done = await self.settle(url)
            self.assertEqual(done["state"], "ready")
            self.assertCountEqual(calls, list(range(done["total"])))
            self.tools.extract_audio.assert_called_once()
            self.assertEqual((await self.client.post(url + "/pause")).status_code, 409)
            self.assertEqual((await self.client.post(url + "/resume")).status_code, 409)
        finally:
            release.set()

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.video_jobs.transcribe_audio", return_value="We have reached the station.")
    async def test_pause_during_audio_extraction_preserves_audio_and_releases_queue(self, transcribe):
        self.tools.probe.return_value = Video((), Stream(1, "eng", "", True), 10)
        extracting = Event()
        release = Event()

        def extract(_, output, *args):
            extracting.set()
            if not release.wait(5):
                raise AssertionError("audio extraction was not released")
            write_pcm(output, TONE * 10)

        self.tools.extract_audio.side_effect = extract
        try:
            first = await self.upload()
            self.assertTrue(await asyncio.to_thread(extracting.wait, 3))
            queued = await self.upload()
            self.assertEqual((await self.client.get(queued)).json()["state"], "queued")
            self.assertEqual((await self.client.post(queued + "/pause")).json()["state"], "paused")
            self.assertEqual((await self.client.post(first + "/pause")).json()["state"], "pausing")
            release.set()
            paused = await self.settle(first)
            self.assertEqual((paused["state"], paused["total"]), ("paused", 0))
            transcribe.assert_not_called()
            # The queued job was cancelled and can run even while the first job is paused.
            self.assertEqual((await self.client.post(queued + "/resume")).status_code, 202)
            self.assertEqual((await self.settle(queued))["state"], "ready")
            self.assertEqual((await self.client.get(first)).json()["state"], "paused")
            self.assertEqual((await self.client.post(first + "/resume")).status_code, 202)
            self.assertEqual((await self.settle(first))["state"], "ready")
            self.assertEqual(self.tools.extract_audio.call_count, 2)
            self.assertEqual(transcribe.call_count, 2)
        finally:
            release.set()

    async def test_reports_missing_media_tools(self):
        with patch.object(self.jobs, "media_tools", return_value=None):
            response = await self.client.post("/api/video/jobs", files={"video": ("video.mp4", b"video")})
            self.assertEqual(response.status_code, 503)
            self.assertIn("ffprobe", response.json()["detail"])


class SpeechErrorTests(unittest.TestCase):
    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.deepseek.httpx.post")
    def test_reports_authentication_and_timeout(self, post):
        with TemporaryDirectory() as directory:
            audio = Path(directory) / "audio.wav"
            audio.write_bytes(b"audio")
            post.return_value = httpx.Response(401, request=httpx.Request("POST", "https://api.deepseek.com/v1/tools/asr"))
            with self.assertRaisesRegex(SpeechError, "认证失败") as context:
                transcribe_audio(audio)
            self.assertFalse(context.exception.retryable)
            post.side_effect = httpx.ReadTimeout("timeout")
            with self.assertRaisesRegex(SpeechError, "超时") as context:
                transcribe_audio(audio)
            self.assertTrue(context.exception.retryable)


if __name__ == "__main__":
    unittest.main()
