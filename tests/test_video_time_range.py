import asyncio
import math
import os
import subprocess
import unittest
import wave
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import httpx

from anki_app.bilibili import BilibiliVideo
from anki_app.main import PROJECT_DIR, app
from anki_app.video_jobs import VideoJobs
from anki_app.video_markdown import (
    EMPTY_ASR_PLACEHOLDER,
    Cue,
    filter_cues_by_time,
    format_empty_ranges,
    format_time_range,
    parse_time_range,
    parse_time_seconds,
    render_documents,
)
from anki_app.video_media import SAMPLE_RATE, MediaTools, Stream, Video
from tests.audio_fixtures import TONE, write_pcm


MULTI_CUE_SRT = """1
00:00:02,000 --> 00:00:05,000
Intro line before range.

2
00:00:09,500 --> 00:00:12,500
Overlapping start sentence.

3
00:00:15,000 --> 00:00:20,000
Middle sentence inside range.

4
00:00:28,000 --> 00:00:31,000
Overlapping end sentence.

5
00:00:35,000 --> 00:00:40,000
Outro line after range.
"""

LINK = "https://www.bilibili.com/video/BV1jJStYBEZo/"


class TimeRangeUtilityTests(unittest.TestCase):
    def test_parse_time_seconds_accepts_seconds_and_clock_formats(self):
        self.assertIsNone(parse_time_seconds(None))
        self.assertIsNone(parse_time_seconds("   "))
        self.assertEqual(parse_time_seconds(0), 0.0)
        self.assertEqual(parse_time_seconds(45), 45.0)
        self.assertEqual(parse_time_seconds("125.5"), 125.5)
        self.assertEqual(parse_time_seconds("01:30"), 90.0)
        self.assertEqual(parse_time_seconds("1：05.25"), 65.25)
        self.assertEqual(parse_time_seconds("01:02:03.5"), 3723.5)

    def test_parse_time_range_validates_and_normalizes(self):
        self.assertEqual(parse_time_range(None, None), (None, None))
        self.assertEqual(parse_time_range("", ""), (None, None))
        self.assertEqual(parse_time_range(0, None), (None, None))
        self.assertEqual(parse_time_range(0, 60), (0.0, 60.0))
        self.assertEqual(parse_time_range("30", "02:00"), (30.0, 120.0))
        self.assertEqual(parse_time_range("30", None), (30.0, None))
        self.assertEqual(parse_time_range(None, "90"), (None, 90.0))

        invalid_pairs = [
            (-1, 10),
            (10, -5),
            (True, 10),
            ("abc", "10"),
            ("01:60", "02:00"),
            ("01:60:00", "02:00:00"),
            ("30", "30"),
            ("60", "30"),
            (None, "0"),
            (math.nan, 10),
            (math.inf, None),
        ]
        for start, end in invalid_pairs:
            with self.subTest(start=start, end=end), self.assertRaises(ValueError):
                parse_time_range(start, end)

    def test_format_time_range_labels(self):
        self.assertIsNone(format_time_range(None, None))
        self.assertEqual(format_time_range(30.0, 120.0), "00:30 – 02:00")
        self.assertEqual(format_time_range(30.5, None), "00:30.5 起")
        self.assertEqual(format_time_range(None, 90.0), "00:00 – 01:30")
        self.assertEqual(format_time_range(3661.0, 3720.0), "01:01:01 – 01:02:00")

    def test_filter_cues_by_time_respects_boundaries(self):
        cues = [
            Cue(2000, 10000, "ends at start"),
            Cue(9500, 12000, "overlaps start"),
            Cue(15000, 20000, "inside"),
            Cue(28000, 31000, "overlaps end"),
            Cue(30000, 35000, "starts at end"),
        ]
        kept = filter_cues_by_time(cues, 10.0, 30.0)
        self.assertEqual([cue.text for cue in kept], ["overlaps start", "inside", "overlaps end"])
        self.assertEqual([cue.text for cue in filter_cues_by_time(cues, 15.0, None)], ["inside", "overlaps end", "starts at end"])
        self.assertEqual([cue.text for cue in filter_cues_by_time(cues, None, 10.0)], ["ends at start", "overlaps start"])

    def test_render_documents_includes_range_only_when_specified(self):
        cues = [Cue(30_000, 40_000, "Hello world.")]
        ranged = render_documents("Clip", cues, False, start_seconds=30.0, end_seconds=90.0)
        self.assertIn("截取范围：00:30 – 01:30", ranged["subtitles"])
        self.assertNotIn("截取范围", ranged["reading"])
        plain = render_documents("Clip", cues, False)
        self.assertNotIn("截取范围", plain["subtitles"])

    def test_empty_asr_placeholder_and_empty_range_formatting(self):
        cues = [
            Cue(0, 90_000, "First spoken segment."),
            Cue(89_000, 145_000, ""),
        ]
        docs = render_documents("Clip", cues, True, start_seconds=0.0, end_seconds=145.0)
        self.assertIn("First spoken segment.", docs["reading"])
        self.assertNotIn(EMPTY_ASR_PLACEHOLDER, docs["reading"])
        self.assertIn("00:01:29.000 → 00:02:25.000", docs["subtitles"])
        self.assertIn(EMPTY_ASR_PLACEHOLDER, docs["subtitles"])

        sub_docs = render_documents("Clip", cues, False)
        self.assertNotIn(EMPTY_ASR_PLACEHOLDER, sub_docs["subtitles"])

        self.assertEqual(format_empty_ranges([(89_000, 145_000)]), "01:29 – 02:25")
        self.assertEqual(
            format_empty_ranges([(267_000, 312_500), (311_500, 357_000), (534_000, 590_000)]),
            "04:27 – 05:57、08:54 – 09:50",
        )


class VideoTimeRangeApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tools = Mock(spec=MediaTools, ffmpeg="ffmpeg")
        self.tools.extract_subtitle_sheets.return_value = []
        self.jobs = VideoJobs(PROJECT_DIR)
        self.jobs.tools = self.tools
        self.enterContext(patch("anki_app.main.video_jobs", self.jobs))
        self.addCleanup(self.jobs._worker.shutdown)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")
        self.addAsyncCleanup(self.client.aclose)

    async def settle(self, url: str) -> dict:
        async with asyncio.timeout(5):
            while True:
                response = await self.client.get(url)
                response.raise_for_status()
                snapshot = response.json()
                if snapshot["state"] in {"ready", "failed", "selecting"}:
                    return snapshot
                await asyncio.sleep(0.03)

    @patch("anki_app.video_jobs.transcribe_audio")
    async def test_local_subtitles_filtered_by_time_range(self, transcribe):
        english = Stream(1, "en", "", True)
        self.tools.probe.return_value = Video((english,), Stream(0, "en", "", True), 60)
        self.tools.extract_subtitles.return_value = MULTI_CUE_SRT

        response = await self.client.post(
            "/api/video/jobs",
            files={"video": ("clip.mkv", b"video")},
            data={"start_seconds": "10", "end_seconds": "00:30"},
        )
        self.assertEqual(response.status_code, 202, response.text)
        snapshot = await self.settle("/api/video/jobs/" + response.json()["id"])

        self.assertEqual(snapshot["state"], "ready")
        self.assertEqual(snapshot["source"], "subtitles")
        self.assertEqual(snapshot["start_seconds"], 10.0)
        self.assertEqual(snapshot["end_seconds"], 30.0)
        self.assertEqual(snapshot["time_range"], "00:10 – 00:30")
        transcribe.assert_not_called()

        reading = snapshot["documents"]["reading"]
        self.assertNotIn("Intro line before range.", reading)
        self.assertIn("Overlapping start sentence.", reading)
        self.assertIn("Middle sentence inside range.", reading)
        self.assertIn("Overlapping end sentence.", reading)
        self.assertNotIn("Outro line after range.", reading)
        self.assertIn("截取范围：00:10 – 00:30", snapshot["documents"]["subtitles"])

    @patch("anki_app.video_jobs.transcribe_audio")
    async def test_local_subtitles_empty_in_range_fails_without_asr_fallback(self, transcribe):
        english = Stream(1, "en", "", True)
        self.tools.probe.return_value = Video((english,), Stream(0, "en", "", True), 120)
        self.tools.extract_subtitles.return_value = MULTI_CUE_SRT

        response = await self.client.post(
            "/api/video/jobs",
            files={"video": ("clip.mkv", b"video")},
            data={"start_seconds": "50", "end_seconds": "90"},
        )
        self.assertEqual(response.status_code, 202)
        snapshot = await self.settle("/api/video/jobs/" + response.json()["id"])

        self.assertEqual(snapshot["state"], "failed")
        self.assertIn("指定时间段", snapshot["message"])
        self.tools.extract_audio.assert_not_called()
        transcribe.assert_not_called()

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.video_jobs.transcribe_audio")
    async def test_local_asr_slices_audio_and_offsets_timestamps(self, transcribe):
        self.tools.probe.return_value = Video((), Stream(0, "en", "", True), 120)

        def extract(_, output, stream, duration, *, start_seconds=None, end_seconds=None):
            self.assertEqual(start_seconds, 30.0)
            self.assertEqual(end_seconds, 45.0)
            write_pcm(output, TONE * 15)

        self.tools.extract_audio.side_effect = extract
        transcribe.return_value = "Sliced transcript line. And here is another line."

        response = await self.client.post(
            "/api/video/jobs",
            files={"video": ("speech.mp4", b"video")},
            data={"start_seconds": "30", "end_seconds": "45"},
        )
        self.assertEqual(response.status_code, 202)
        snapshot = await self.settle("/api/video/jobs/" + response.json()["id"])

        self.assertEqual(snapshot["state"], "ready")
        self.assertEqual(snapshot["source"], "asr")
        self.assertIn("00:00:30.000 → 00:00:45.000", snapshot["documents"]["subtitles"])
        self.assertIn("截取范围：00:30 – 00:45", snapshot["documents"]["subtitles"])
        self.assertIn("Sliced transcript line.", snapshot["documents"]["reading"])

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    async def test_local_asr_rejects_start_beyond_duration(self):
        self.tools.probe.return_value = Video((), Stream(0, "en", "", True), 40)

        response = await self.client.post(
            "/api/video/jobs",
            files={"video": ("short.mp4", b"video")},
            data={"start_seconds": "50", "end_seconds": "60"},
        )
        self.assertEqual(response.status_code, 202)
        snapshot = await self.settle("/api/video/jobs/" + response.json()["id"])

        self.assertEqual(snapshot["state"], "failed")
        self.assertIn("超过了视频总时长", snapshot["message"])
        self.tools.extract_audio.assert_not_called()

    async def test_rejects_invalid_time_range_on_local_and_bilibili_routes(self):
        bad_local = await self.client.post(
            "/api/video/jobs",
            files={"video": ("clip.mp4", b"video")},
            data={"start_seconds": "60", "end_seconds": "30"},
        )
        self.assertEqual(bad_local.status_code, 400)
        self.assertIn("结束时间必须大于开始时间", bad_local.json()["detail"])

        bad_bilibili = await self.client.post(
            "/api/video/jobs/bilibili",
            json={"url": LINK, "start_seconds": "bad", "end_seconds": 30},
        )
        self.assertEqual(bad_bilibili.status_code, 400)
        self.assertIn("格式不正确", bad_bilibili.json()["detail"])

    @patch("anki_app.video_jobs.open_bilibili")
    async def test_bilibili_subtitles_filtered_by_time_range(self, open_video):
        video = open_video.return_value.__enter__.return_value
        video.title = "Bilibili Range Demo"
        video.english_subtitles.return_value = [
            Cue(1000, 4000, "Before window."),
            Cue(12000, 18000, "Inside window."),
            Cue(40000, 45000, "After window."),
        ]

        response = await self.client.post(
            "/api/video/jobs/bilibili",
            json={"url": LINK, "start_seconds": 10, "end_seconds": 30},
        )
        self.assertEqual(response.status_code, 202, response.text)
        snapshot = await self.settle("/api/video/jobs/" + response.json()["id"])

        self.assertEqual(snapshot["state"], "ready")
        self.assertEqual(snapshot["source"], "bilibili_subtitles")
        self.assertEqual(snapshot["time_range"], "00:10 – 00:30")
        self.assertIn("Inside window.", snapshot["documents"]["reading"])
        self.assertNotIn("Before window.", snapshot["documents"]["reading"])
        self.assertNotIn("After window.", snapshot["documents"]["reading"])
        video.download_audio.assert_not_called()

    @patch("anki_app.video_jobs.open_bilibili")
    async def test_bilibili_subtitles_empty_in_range_fails_without_downloading_audio(self, open_video):
        video = open_video.return_value.__enter__.return_value
        video.title = "Bilibili Range Demo"
        video.english_subtitles.return_value = [Cue(1000, 4000, "Only intro.")]

        response = await self.client.post(
            "/api/video/jobs/bilibili",
            json={"url": LINK, "start_seconds": 20, "end_seconds": 40},
        )
        self.assertEqual(response.status_code, 202)
        snapshot = await self.settle("/api/video/jobs/" + response.json()["id"])

        self.assertEqual(snapshot["state"], "failed")
        self.assertIn("指定时间段", snapshot["message"])
        video.download_audio.assert_not_called()

    @patch("anki_app.video_jobs.api_key", return_value="test")
    async def test_bilibili_rejects_start_beyond_video_duration_before_audio_download(self, _):
        video = Mock(spec=BilibiliVideo)
        video.title = "Short Bilibili Video"
        video.duration = 25.0
        video.english_subtitles.return_value = []
        video.has_audio = True
        video.unavailable_subtitles = None

        @contextmanager
        def fake_open(link, directory, ffmpeg):
            yield video

        with patch("anki_app.video_jobs.open_bilibili", side_effect=fake_open):
            response = await self.client.post(
                "/api/video/jobs/bilibili",
                json={"url": LINK, "start_seconds": 30, "end_seconds": 50},
            )
            self.assertEqual(response.status_code, 202)
            snapshot = await self.settle("/api/video/jobs/" + response.json()["id"])

        self.assertEqual(snapshot["state"], "failed")
        self.assertIn("超过了视频总时长", snapshot["message"])
        video.download_audio.assert_not_called()

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.video_jobs.transcribe_audio")
    async def test_asr_preserves_dialogue_and_reports_empty_tail(self, transcribe):
        self.tools.probe.return_value = Video((), Stream(0, "jpn", "", True), 145)
        self.tools.extract_audio.side_effect = lambda _, out, *a, **kw: write_pcm(out, TONE * 145)
        self.tools.extract_subtitle_sheets.return_value = []

        def recognize(path):
            index = int(path.parent.name.split("_")[1])
            return [
                "ゆみやで学校へ。はい、もしもし。今日はいい天気ですね。",
                "これは便利だな。マトは忘れずに持っててね。",
                "次は学校まで一緒に歩いて行きましょうね。",
                "そろそろ時間だから、準備を始めましょう。",
                "", "", "",
            ][index]

        transcribe.side_effect = recognize
        response = await self.client.post(
            "/api/video/jobs",
            files={"video": ("anime.mp4", b"video")},
            data={"language": "ja", "start_seconds": "0", "end_seconds": "02:25"},
        )
        self.assertEqual(response.status_code, 202, response.text)
        snapshot = await self.settle("/api/video/jobs/" + response.json()["id"])

        self.assertEqual(snapshot["state"], "ready")
        self.assertEqual((snapshot["completed"], snapshot["total"]), (7, 7))
        self.assertEqual(transcribe.call_count, 7)
        self.assertIn("ゆみやで学校へ", snapshot["documents"]["reading"])
        self.assertIn("マトは忘れずに持っててね", snapshot["documents"]["reading"])
        self.assertNotIn(EMPTY_ASR_PLACEHOLDER, snapshot["documents"]["reading"])
        self.assertIn("00:01:20.000 → 00:02:25.000", snapshot["documents"]["subtitles"])
        self.assertIn(EMPTY_ASR_PLACEHOLDER, snapshot["documents"]["subtitles"])
        self.assertIn("01:20 – 02:25", snapshot["notice"])

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.video_jobs.transcribe_audio", return_value="")
    async def test_silence_without_subtitles_skips_asr_and_fails(self, transcribe):
        self.tools.extract_subtitle_sheets.return_value = []
        self.tools.probe.return_value = Video((), Stream(0, "en", "", True), 50)

        def extract(_, output, stream, duration, *, start_seconds=None, end_seconds=None):
            with wave.open(str(output), "wb") as wav:
                wav.setparams((1, 2, SAMPLE_RATE, 0, "NONE", "not compressed"))
                wav.writeframes(b"\0" * SAMPLE_RATE * 2 * 50)

        self.tools.extract_audio.side_effect = extract
        response = await self.client.post("/api/video/jobs", files={"video": ("silent.mp4", b"video")})
        self.assertEqual(response.status_code, 202)
        snapshot = await self.settle("/api/video/jobs/" + response.json()["id"])
        self.assertEqual(snapshot["state"], "failed")
        self.assertIn("没有识别到可用的文字", snapshot["message"])
        transcribe.assert_not_called()


class FFmpegAudioTrimTests(unittest.TestCase):
    def test_extract_audio_trims_exact_range_with_local_ffmpeg(self):
        tools = MediaTools.discover(PROJECT_DIR)
        if tools is None:
            self.skipTest("FFmpeg not installed")
        with TemporaryDirectory() as directory:
            source = Path(directory) / "source.wav"
            output = Path(directory) / "sliced.wav"
            subprocess.run(
                [
                    tools.ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                    "-i", "sine=frequency=440:duration=6", "-ar", "44100", "-ac", "2", str(source),
                ],
                check=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            media = tools.probe(source, require_video=False)
            self.assertIsNotNone(media.audio)
            tools.extract_audio(source, output, media.audio, media.duration, start_seconds=1.5, end_seconds=4.0)
            with wave.open(str(output), "rb") as wav:
                self.assertEqual(wav.getnchannels(), 1)
                self.assertEqual(wav.getframerate(), SAMPLE_RATE)
                self.assertEqual(wav.getnframes(), int(2.5 * SAMPLE_RATE))


if __name__ == "__main__":
    unittest.main()
