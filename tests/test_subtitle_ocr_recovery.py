import asyncio
import json
import os
import subprocess
import unittest
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock, patch

import httpx

from anki_app.bilibili import BilibiliVideo, _ExtractorLog
from anki_app.image_ocr import (
    ImageOCRError,
    SubtitleLayoutSample,
    _extract_video_subtitle_lines_vision,
    extract_video_subtitle_lines,
    merge_subtitle_ocr_lines,
)
from anki_app.main import PROJECT_DIR, app
import anki_app.video_jobs as pipeline
from anki_app.video_jobs import VideoJobs
from anki_app.subtitle_timeline import Transcript
from anki_app.video_markdown import Cue, EMPTY_ASR_PLACEHOLDER
from anki_app.video_media import BOTTOM_SUBTITLE_CROP_RATIO, MediaError, MediaTools, Stream, Video, timed_sheets
from tests.audio_fixtures import TONE, write_pcm


FAKE_JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 32
LINK = "https://www.bilibili.com/video/BV1m9RWYxEho/"


class SubtitleOcrUtilityTests(unittest.TestCase):
    def test_place_name_with_single_kanji_noun_survives_language_filter(self):
        lines = ["富士山", "来了", "東京駅", "得救了", "最高"]
        self.assertEqual(merge_subtitle_ocr_lines([lines], "ja"), "富士山。東京駅。最高。")

    def test_merge_subtitle_ocr_lines_deduplicates_across_sheets_and_formats_languages(self):
        ja_text = merge_subtitle_ocr_lines(
            [
                ["ジャイアン 前 前", "ぶつかる", "ダメだ〜"],
                ["ダメだ～", "ダメだ〜！", "危なーい", "助かった"],
                ["   ", "12345"],
            ],
            "ja",
        )
        self.assertEqual(ja_text, "ジャイアン 前 前。ぶつかる。ダメだ〜！危なーい。助かった。")

        en_text = merge_subtitle_ocr_lines(
            [
                ["Look out ahead!", "We are going to crash."],
                ["We are going to crash", "Hold on tight!"],
                ["中文翻译忽略"],
            ],
            "en",
        )
        self.assertEqual(en_text, "Look out ahead! We are going to crash. Hold on tight!")

    def test_adjacent_ocr_variants_are_voted_without_erasing_other_dialogue(self):
        correct = "学校に置いたのは黄色だから 黄色の矢だよ"
        corrupted = "学校配置いたのは黄色だから 黄色の矢だよ"
        text = merge_subtitle_ocr_lines([[correct, corrupted, correct, "よーし"]], "ja")
        self.assertEqual(text, correct + "。よーし。")

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.image_ocr.httpx.post")
    def test_extract_video_subtitle_lines_uses_json_mode_and_filters_language(self, post):
        post.return_value = httpx.Response(
            200,
            request=httpx.Request("POST", "https://api.deepseek.com/chat/completions"),
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {"lines": ["ねえ ジャイアン", "   ", "123", "オレが知るかよ"]},
                                ensure_ascii=False,
                            )
                        }
                    }
                ]
            },
        )
        lines = _extract_video_subtitle_lines_vision(FAKE_JPEG, "ja")
        self.assertEqual(lines, ["ねえ ジャイアン", "オレが知るかよ"])
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["response_format"], {"type": "json_object"})
        self.assertEqual(payload["thinking"], {"type": "disabled"})

        post.return_value = httpx.Response(
            200,
            request=httpx.Request("POST", "https://api.deepseek.com/chat/completions"),
            json={"choices": [{"message": {"content": '{"lines": []}'}}]},
        )
        self.assertEqual(_extract_video_subtitle_lines_vision(FAKE_JPEG, "en"), [])

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.image_ocr.httpx.post")
    def test_invalid_ocr_response_is_retried_and_chinese_lines_are_filtered(self, post):
        response = lambda content: httpx.Response(
            200, request=httpx.Request("POST", "https://api.deepseek.com/chat/completions"),
            json={"choices": [{"message": {"content": content}, "finish_reason": "stop"}]},
        )
        post.side_effect = [
            response(""),
            response(json.dumps({"lines": ["别别别别别！你个妈，全部扛来点掉！你快把棍子改了。来了。", "大丈夫。", "危ない！"]}, ensure_ascii=False)),
        ]
        self.assertEqual(_extract_video_subtitle_lines_vision(FAKE_JPEG, "ja"), ["大丈夫。", "危ない！"])
        self.assertEqual(post.call_count, 2)

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.image_ocr.httpx.post")
    def test_dedicated_ocr_reads_bilingual_captions_without_chinese_translation(self, post):
        post.return_value = httpx.Response(
            200, request=httpx.Request("POST", "https://api.deepseek.com/v1/tools/ocr"),
            json={"pages": [{"finish_reason": "stop", "text": "得救啦\n\n助かった\n\n得救啦\n\n助かった\n\n来了来了\n\n来た 来た"}]},
        )
        lines = extract_video_subtitle_lines(FAKE_JPEG, "ja")
        self.assertEqual(merge_subtitle_ocr_lines([lines], "ja"), "助かった。来た 来た。")
        self.assertEqual(post.call_args.args[0], "https://api.deepseek.com/v1/tools/ocr")
        self.assertEqual(post.call_args.kwargs["data"], {"purpose": "text_recognition"})

    def test_bilibili_video_stream_source_prefers_720p_h264_and_sets_referer(self):
        with TemporaryDirectory() as directory:
            video = BilibiliVideo(
                Mock(),
                {
                    "title": "Demo",
                    "http_headers": {"User-Agent": "CustomUA"},
                    "formats": [
                        {"vcodec": "none", "acodec": "aac", "url": "https://cdn.example/audio.m4s"},
                        {"vcodec": "avc1", "height": 360, "url": "https://cdn.example/360.m4s"},
                        {"vcodec": "hev1", "height": 720, "url": "https://cdn.example/720_hevc.m4s"},
                        {"vcodec": "avc1.640028", "height": 720, "url": "https://cdn.example/720_h264.m4s"},
                        {"vcodec": "avc1", "height": 1080, "url": "https://cdn.example/1080.m4s"},
                        {"vcodec": "avc1", "height": 720, "has_drm": True, "url": "https://cdn.example/drm.m4s"},
                    ],
                },
                _ExtractorLog(),
                Path(directory),
            )
            stream_source = video.video_stream_source()
            self.assertIsNotNone(stream_source)
            url, headers = stream_source
            self.assertEqual(url, "https://cdn.example/720_h264.m4s")
            self.assertEqual(headers["Referer"], "https://www.bilibili.com/")
            self.assertEqual(headers["User-Agent"], "CustomUA")

            audio_only = BilibiliVideo(
                Mock(),
                {"title": "AudioOnly", "formats": [{"vcodec": "none", "acodec": "aac", "url": "https://a"}]},
                _ExtractorLog(),
                Path(directory),
            )
            self.assertIsNone(audio_only.video_stream_source())

    def test_ffmpeg_extract_subtitle_sheets_from_local_video(self):
        tools = MediaTools.discover(PROJECT_DIR)
        if tools is None:
            self.skipTest("FFmpeg not installed")
        with TemporaryDirectory() as directory:
            video_path = Path(directory) / "sample.mp4"
            subprocess.run(
                [
                    tools.ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=5:duration=5",
                    "-c:v", "mpeg4", "-pix_fmt", "yuv420p", str(video_path),
                ],
                check=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            sheets = tools.extract_subtitle_sheets(video_path, Path(directory) / "sheets", 0.5, 4.5, fps=1.0, rows=2)
            self.assertEqual(len(sheets), 2)
            for sheet in sheets:
                self.assertTrue(sheet.is_file())
                self.assertTrue(sheet.read_bytes().startswith(b"\xff\xd8\xff"))


class VideoJobsOcrRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tools = Mock(spec=MediaTools, ffmpeg="ffmpeg")
        self.tools.extract_subtitle_sheets.return_value = []
        self.jobs = VideoJobs(PROJECT_DIR)
        self.jobs.tools = self.tools
        self.enterContext(patch("anki_app.main.video_jobs", self.jobs))
        def inspect(data, language):
            lines = pipeline.extract_video_subtitle_lines(data, language, focused=False)
            return SubtitleLayoutSample(lines, False)

        self.enterContext(patch("anki_app.video_jobs.inspect_video_subtitle_layout", side_effect=inspect))
        self.addCleanup(self.jobs._worker.shutdown)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")
        self.addAsyncCleanup(self.client.aclose)

    async def settle(self, url: str) -> dict:
        async with asyncio.timeout(5):
            while True:
                response = await self.client.get(url)
                response.raise_for_status()
                snapshot = response.json()
                if snapshot["state"] in {"ready", "failed", "selecting", "paused"}:
                    return snapshot
                await asyncio.sleep(0.03)

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.video_jobs.transcribe_audio")
    async def test_valid_speech_stops_probing_unsubtitled_videos_and_skips_audio_only(self, transcribe):
        self.tools.extract_audio.side_effect = lambda _, out, *a, **kw: write_pcm(out, TONE * 80)
        for language, track, caption in (
            ("en", "eng", "The train arrived at the station and the passengers were ready to get off."),
            ("ja", "jpn", "電車が駅に到着しました。乗客たちは荷物を持ってホームに降りました。"),
        ):
            with self.subTest(language=language):
                transcribe.reset_mock()
                self.tools.extract_subtitle_sheets.reset_mock()
                self.tools.probe.return_value = Video((), Stream(0, track, "", True), 80, has_video=True)
                transcribe.return_value = caption
                response = await self.client.post(
                    "/api/video/jobs", files={"video": ("lecture.mp4", b"video")}, data={"language": language},
                )
                result = await self.settle("/api/video/jobs/" + response.json()["id"])
                self.assertEqual((result["state"], result["source"]), ("ready", "asr"))
                self.assertIn(caption, result["documents"]["reading"])
                self.assertEqual(transcribe.call_count, result["total"])
                self.assertEqual(self.tools.extract_subtitle_sheets.call_count, pipeline.HARD_SUBTITLE_PROBE_LIMIT)

        # Audio-only inputs never probe screen subtitles.
        transcribe.reset_mock()
        self.tools.extract_subtitle_sheets.reset_mock()
        self.tools.probe.return_value = Video((), Stream(0, "jpn", "", True), 80, has_video=False)
        transcribe.return_value = "電車が駅に到着しました。乗客たちは荷物を持ってホームに降りました。"
        response = await self.client.post(
            "/api/video/jobs", files={"video": ("podcast.mp4", b"video")}, data={"language": "ja"},
        )
        result = await self.settle("/api/video/jobs/" + response.json()["id"])
        self.assertEqual((result["state"], result["source"]), ("ready", "asr"))
        self.tools.extract_subtitle_sheets.assert_not_called()

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.video_jobs.transcribe_audio")
    @patch.object(VideoJobs, "_read_screen")
    async def test_fluent_homophone_asr_is_replaced_by_verified_hard_subtitles_persistently(self, read_screen, transcribe):
        self.tools.probe.return_value = Video((), Stream(0, "jpn", "", True), 160, has_video=True)
        self.tools.extract_audio.side_effect = lambda _, out, *a, **kw: write_pcm(out, TONE * 160)
        audio_indices = []

        def speech(path):
            index = int(path.parent.name.split("_")[1])
            audio_indices.append(index)
            return "どうなってんだ？実際にタランブル！何時だと思ったんだ？"

        def visual(job, source, media, cue, directory):
            if cue.start_ms < 40_000:
                return [Transcript(Cue(cue.start_ms, cue.end_ms, "どうなってんだ。実に たるんどる。何時だと思っとるんだ。"), "screen")]
            return [Transcript(Cue(cue.start_ms, cue.end_ms, f"第{cue.start_ms // 1000}秒の授業が始まりました。しっかり聞いてください。"), "screen")]

        transcribe.side_effect = speech
        read_screen.side_effect = visual
        response = await self.client.post(
            "/api/video/jobs", files={"video": ("doraemon.mp4", b"video")}, data={"language": "ja"},
        )
        result = await self.settle("/api/video/jobs/" + response.json()["id"])
        self.assertEqual((result["state"], result["source"]), ("ready", "screen_ocr"))
        self.assertIn("実に たるんどる", result["documents"]["reading"])
        self.assertNotIn("実際にタランブル", result["documents"]["reading"])
        # Once hard subtitles are verified, later segments (including index 5) stay screen-first.
        self.assertNotIn(5, audio_indices)
        self.assertLessEqual(len(audio_indices), 2)

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.video_jobs.transcribe_audio")
    @patch.object(VideoJobs, "_read_screen")
    async def test_partial_empty_sheet_keeps_matching_captions_and_fills_only_gap(self, read_screen, transcribe):
        self.tools.probe.return_value = Video((), Stream(0, "jpn", "", True), 20, has_video=True)
        self.tools.extract_audio.side_effect = lambda _, out, *a, **kw: write_pcm(out, TONE * 20)
        asr_calls = []

        def speech(path):
            asr_calls.append(path)
            if len(asr_calls) == 1:
                return "間に合った。どうなってんだ？実際にタランブル！何時だと思ったんだ？"
            return "間に合った。"

        def visual(job, source, media, cue, directory):
            return [
                Transcript(Cue(0, 10000, ""), "missing"),
                Transcript(Cue(10000, 20000, "どうなってんだ。実に たるんどる。何時だと思っとるんだ。"), "screen"),
            ]

        transcribe.side_effect = speech
        read_screen.side_effect = visual
        response = await self.client.post(
            "/api/video/jobs", files={"video": ("clip.mp4", b"video")}, data={"language": "ja"},
        )
        result = await self.settle("/api/video/jobs/" + response.json()["id"])
        self.assertEqual((result["state"], result["source"]), ("ready", "screen_ocr"))
        self.assertIn("間に合った", result["documents"]["reading"])
        self.assertIn("実に たるんどる", result["documents"]["reading"])
        self.assertNotIn("実際にタランブル", result["documents"]["reading"])
        self.assertEqual(len(asr_calls), 2)

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.video_jobs.transcribe_audio", return_value="")
    @patch("anki_app.video_jobs.extract_video_subtitle_lines")
    async def test_empty_opening_sheet_does_not_lock_broad_crop_layout(self, ocr, transcribe):
        self.tools.probe.return_value = Video((), Stream(0, "jpn", "", True), 60, has_video=True)
        self.tools.extract_audio.side_effect = lambda _, out, *a, **kw: write_pcm(out, TONE * 60)
        crops = []
        caption = "実に たるんどる。何時だと思っとるんだ。"

        def capture(source, directory, start, end, **kwargs):
            crops.append((round(start), kwargs.get("crop_ratio")))
            directory.mkdir(parents=True, exist_ok=True)
            marker = f":{round(start)}:{kwargs.get('crop_ratio')}".encode("ascii")
            paths = []
            for number, _ in enumerate(timed_sheets([], round(start * 1000), round(end * 1000), **{k: kwargs[k] for k in ("fps", "rows") if k in kwargs}), 1):
                sheet = directory / f"sheet_{number:03d}.jpg"
                sheet.write_bytes(FAKE_JPEG + marker)
                paths.append(sheet)
            return paths

        def inspect(data, language):
            if data.endswith(b":0:None"):
                return SubtitleLayoutSample([], False)
            return SubtitleLayoutSample([caption], True)

        self.tools.extract_subtitle_sheets.side_effect = capture
        ocr.return_value = [caption]
        with patch("anki_app.video_jobs.inspect_video_subtitle_layout", side_effect=inspect):
            response = await self.client.post(
                "/api/video/jobs", files={"video": ("opening.mp4", b"video")}, data={"language": "ja"},
            )
            result = await self.settle("/api/video/jobs/" + response.json()["id"])
        self.assertEqual((result["state"], result["source"]), ("ready", "screen_ocr"))
        self.assertIn((20, BOTTOM_SUBTITLE_CROP_RATIO), crops)
        self.assertIn((40, BOTTOM_SUBTITLE_CROP_RATIO), crops)
        self.assertIn("单独识别", result["notice"])

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.video_jobs.transcribe_audio")
    @patch.object(VideoJobs, "_read_screen")
    async def test_hard_subtitle_mode_exits_when_captions_disappear(self, read_screen, transcribe):
        self.tools.probe.return_value = Video((), Stream(0, "jpn", "", True), 140, has_video=True)
        self.tools.extract_audio.side_effect = lambda _, out, *a, **kw: write_pcm(out, TONE * 140)
        visual_starts = []

        def speech(path):
            index = int(path.parent.name.split("_")[1])
            if index < 2:
                return "どうなってんだ？実際にタランブル！何時だと思ったんだ？"
            return f"第{index}段の音声です。ここからは画面に字幕がありません。"

        def visual(job, source, media, cue, directory):
            visual_starts.append(cue.start_ms)
            if cue.start_ms < 40_000:
                return [Transcript(Cue(cue.start_ms, cue.end_ms, "どうなってんだ。実に たるんどる。何時だと思っとるんだ。"), "screen")]
            return []

        transcribe.side_effect = speech
        read_screen.side_effect = visual
        response = await self.client.post(
            "/api/video/jobs", files={"video": ("mixed.mp4", b"video")}, data={"language": "ja"},
        )
        result = await self.settle("/api/video/jobs/" + response.json()["id"])
        self.assertEqual((result["state"], result["source"]), ("ready", "screen_ocr"))
        self.assertIn("実に たるんどる", result["documents"]["reading"])
        self.assertIn("第6段の音声です", result["documents"]["reading"])
        # After 2 consecutive empty-screen segments (40s and 60s), later segments stop probing screen.
        self.assertNotIn(120_000, visual_starts)

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.video_jobs.transcribe_audio")
    @patch.object(VideoJobs, "_read_screen")
    async def test_recurring_asr_mismatch_prefers_screen_then_rechecks_audio(self, read_screen, transcribe):
        self.tools.probe.return_value = Video((), Stream(0, "jpn", "", True), 180, has_video=True)
        self.tools.extract_audio.side_effect = lambda _, out, *a, **kw: write_pcm(out, TONE * 180)
        audio_indices = []
        visual_starts = []

        def speech(path):
            index = int(path.parent.name.split("_")[1])
            audio_indices.append(index)
            if index >= 5:
                return "ここからは新しい話題です。音声の説明をそのまま使います。"
            return "全部扛来点掉！"

        def visual(job, source, media, cue, directory):
            visual_starts.append(cue.start_ms)
            text = f"第{cue.start_ms // 1000}秒から、図書館での出来事を詳しく説明しています。"
            return [Transcript(Cue(cue.start_ms, cue.end_ms, text), "screen")]

        transcribe.side_effect = speech
        read_screen.side_effect = visual
        response = await self.client.post(
            "/api/video/jobs", files={"video": ("documentary.mp4", b"video")}, data={"language": "ja"},
        )
        result = await self.settle("/api/video/jobs/" + response.json()["id"])
        self.assertEqual((result["state"], result["source"]), ("ready", "screen_ocr"))
        self.assertTrue({0, 1, 5}.issubset(audio_indices))
        self.assertLess(len(audio_indices), result["total"])
        self.assertNotIn(100_000, visual_starts)
        self.assertIn("図書館での出来事", result["documents"]["reading"])
        self.assertIn("ここからは新しい話題です", result["documents"]["reading"])
        self.assertNotIn(EMPTY_ASR_PLACEHOLDER, result["documents"]["subtitles"])

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.video_jobs.transcribe_audio")
    @patch("anki_app.video_jobs.extract_video_subtitle_lines")
    async def test_verified_lower_subtitle_row_is_used_for_later_segments(self, ocr, transcribe):
        self.tools.probe.return_value = Video((), Stream(0, "jpn", "", True), 40, has_video=True)
        self.tools.extract_audio.side_effect = lambda _, out, *a, **kw: write_pcm(out, TONE * 40)
        transcribe.return_value = ""
        crops = []
        caption = "はい 今すぐ。ちょっと行ってくる。"

        def capture(source, directory, start, end, **kwargs):
            crops.append(kwargs.get("crop_ratio"))
            directory.mkdir(parents=True, exist_ok=True)
            paths = []
            for number, _ in enumerate(timed_sheets([], round(start * 1000), round(end * 1000), **{k: kwargs[k] for k in ("fps", "rows") if k in kwargs}), 1):
                sheet = directory / f"sheet_{number:03d}.jpg"
                sheet.write_bytes(FAKE_JPEG)
                paths.append(sheet)
            return paths

        self.tools.extract_subtitle_sheets.side_effect = capture
        ocr.return_value = [caption]
        with patch("anki_app.video_jobs.inspect_video_subtitle_layout", return_value=SubtitleLayoutSample([caption], True)):
            response = await self.client.post(
                "/api/video/jobs", files={"video": ("anime.mp4", b"video")}, data={"language": "ja"},
            )
            result = await self.settle("/api/video/jobs/" + response.json()["id"])
        self.assertEqual(result["state"], "ready")
        self.assertEqual(result["source"], "screen_ocr")
        self.assertEqual(crops, [None, BOTTOM_SUBTITLE_CROP_RATIO, BOTTOM_SUBTITLE_CROP_RATIO])
        self.assertIn("单独识别", result["notice"])
        self.assertTrue(all(call.kwargs["focused"] for call in ocr.call_args_list))
        self.assertEqual(transcribe.call_count, 2)

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.video_jobs.transcribe_audio")
    @patch("anki_app.video_jobs.extract_video_subtitle_lines")
    async def test_wrong_lower_row_location_keeps_full_dialogue_area(self, ocr, transcribe):
        self.tools.probe.return_value = Video((), Stream(0, "jpn", "", True), 40, has_video=True)
        self.tools.extract_audio.side_effect = lambda _, out, *a, **kw: write_pcm(out, TONE * 40)
        transcribe.return_value = ""
        crops = []
        caption = "学校に置いたのは黄色だから 黄色の矢だよ"

        def capture(source, directory, start, end, **kwargs):
            crops.append(kwargs.get("crop_ratio"))
            directory.mkdir(parents=True, exist_ok=True)
            paths = []
            for number, _ in enumerate(timed_sheets([], round(start * 1000), round(end * 1000), **{k: kwargs[k] for k in ("fps", "rows") if k in kwargs}), 1):
                sheet = directory / f"sheet_{number:03d}.jpg"
                sheet.write_bytes(FAKE_JPEG)
                paths.append(sheet)
            return paths

        self.tools.extract_subtitle_sheets.side_effect = capture
        ocr.side_effect = lambda data, lang, *, focused: ["関係ない文字"] if focused else [caption]
        with patch("anki_app.video_jobs.inspect_video_subtitle_layout", return_value=SubtitleLayoutSample([caption], True)):
            response = await self.client.post(
                "/api/video/jobs", files={"video": ("anime.mp4", b"video")}, data={"language": "ja"},
            )
            result = await self.settle("/api/video/jobs/" + response.json()["id"])
        self.assertEqual(result["state"], "ready")
        self.assertEqual(crops, [None, BOTTOM_SUBTITLE_CROP_RATIO, None])
        self.assertNotIn("関係ない文字", result["documents"]["reading"])
        self.assertEqual(transcribe.call_count, 2)

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.video_jobs.transcribe_audio", return_value="")
    @patch("anki_app.video_jobs.extract_video_subtitle_lines")
    async def test_subtitle_position_change_recovers_from_full_dialogue_area(self, ocr, transcribe):
        self.tools.probe.return_value = Video((), Stream(0, "jpn", "", True), 40, has_video=True)
        self.tools.extract_audio.side_effect = lambda _, out, *a, **kw: write_pcm(out, TONE * 40)
        first_caption = "今日は図書館へ行って本を読みます。"
        later_caption = "来週の授業について考えてみましょう。"

        def capture(source, directory, start, end, **kwargs):
            directory.mkdir(parents=True, exist_ok=True)
            marker = directory.name.encode("ascii")
            paths = []
            for number, _ in enumerate(timed_sheets([], round(start * 1000), round(end * 1000)), 1):
                sheet = directory / f"sheet_{number:03d}.jpg"
                sheet.write_bytes(FAKE_JPEG + marker)
                paths.append(sheet)
            return paths

        def recognize(data, language, *, focused):
            if data.endswith(b"focused"):
                return [first_caption]
            return [] if focused else [later_caption]

        self.tools.extract_subtitle_sheets.side_effect = capture
        ocr.side_effect = recognize
        with patch("anki_app.video_jobs.inspect_video_subtitle_layout", return_value=SubtitleLayoutSample([first_caption], True)):
            response = await self.client.post(
                "/api/video/jobs", files={"video": ("lesson.mp4", b"video")}, data={"language": "ja"},
            )
            result = await self.settle("/api/video/jobs/" + response.json()["id"])
        self.assertEqual((result["state"], result["source"]), ("ready", "screen_ocr"))
        self.assertIn(first_caption, result["documents"]["reading"])
        self.assertIn(later_caption, result["documents"]["reading"])
        self.assertTrue(any(call.args[1].name == "broad" for call in self.tools.extract_subtitle_sheets.call_args_list))

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.video_jobs.transcribe_audio")
    @patch.object(VideoJobs, "_read_screen")
    async def test_pause_during_ocr_reuses_completed_segments(self, read_screen, transcribe):
        self.tools.probe.return_value = Video((), Stream(0, "jpn", "", True), 80, has_video=True)
        self.tools.extract_audio.side_effect = lambda _, out, *a, **kw: write_pcm(out, TONE * 80)
        transcribe.return_value = ""
        reading_sample = Event()
        release = Event()
        starts = []

        def recognize(job, source, media, cue, directory):
            starts.append(cue.start_ms)
            if len(starts) == 2:
                reading_sample.set()
            if not release.wait(5):
                raise AssertionError("screen sample was not released")
            return [Transcript(Cue(cue.start_ms, cue.end_ms, "危ない！逃げろ！"), "screen")]

        read_screen.side_effect = recognize
        try:
            response = await self.client.post(
                "/api/video/jobs", files={"video": ("anime.mp4", b"video")}, data={"language": "ja"},
            )
            self.assertEqual(response.status_code, 202)
            url = "/api/video/jobs/" + response.json()["id"]
            self.assertTrue(await asyncio.to_thread(reading_sample.wait, 3))
            self.assertEqual((await self.client.post(url + "/pause")).json()["state"], "pausing")
            release.set()
            paused = await self.settle(url)
            self.assertEqual((paused["state"], paused["completed"]), ("paused", 2))
            self.assertCountEqual(starts, [0, 20000])
            self.assertEqual((await self.client.post(url + "/resume")).status_code, 202)
            done = await self.settle(url)
            self.assertEqual((done["state"], done["source"]), ("ready", "screen_ocr"))
            self.assertCountEqual(starts, [0, 20000, 40000, 60000])
            self.assertEqual(transcribe.call_count, 4)
        finally:
            release.set()

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.video_jobs.extract_video_subtitle_lines")
    @patch("anki_app.video_jobs.transcribe_audio")
    async def test_repeated_fixed_screen_text_does_not_change_asr_priority(self, transcribe, ocr_lines):
        self.tools.probe.return_value = Video((), Stream(0, "jpn", "", True), 125, has_video=True)
        self.tools.extract_audio.side_effect = lambda _, out, *a, **kw: write_pcm(out, TONE * 125)

        def fake_sheets(source, directory, start_sec, end_sec, **kwargs):
            sheet_count = len(list(timed_sheets([], round(start_sec * 1000), round(end_sec * 1000))))
            paths = []
            for count in range(1, sheet_count + 1):
                path = directory / f"sheet_{count:03d}.jpg"
                path.write_bytes(FAKE_JPEG)
                paths.append(path)
            return paths

        self.tools.extract_subtitle_sheets.side_effect = fake_sheets
        transcribe.return_value = "别别别别别！你个妈，全部扛来点掉！你快把棍子改了。来了。"
        ocr_lines.return_value = ["ジャイアン 前 前", "ぶつかる"]
        response = await self.client.post(
            "/api/video/jobs", files={"video": ("anime.mp4", b"video")}, data={"language": "ja"},
        )
        self.assertEqual(response.status_code, 202)
        snapshot = await self.settle("/api/video/jobs/" + response.json()["id"])
        self.assertEqual(snapshot["state"], "ready")
        self.assertEqual(snapshot["source"], "screen_ocr")
        self.assertIn("ジャイアン", snapshot["documents"]["reading"])
        self.assertNotIn("别别别", snapshot["documents"]["reading"])
        self.assertEqual(transcribe.call_count, snapshot["total"])

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.video_jobs.extract_video_subtitle_lines")
    @patch("anki_app.video_jobs.transcribe_audio")
    async def test_local_empty_asr_tail_recovered_via_screen_subtitle_ocr(self, transcribe, ocr_lines):
        self.tools.probe.return_value = Video((), Stream(0, "jpn", "", True), 40, has_video=True)
        self.tools.extract_audio.side_effect = lambda _, out, *a, **kw: write_pcm(out, TONE * 40)

        def fake_sheets(source, out_dir, start_sec, end_sec, **kwargs):
            self.assertIsInstance(source, Path)
            if start_sec == 0:
                return []
            self.assertAlmostEqual(start_sec, 20.0, places=2)
            self.assertAlmostEqual(end_sec, 40.0, places=2)
            out_dir.mkdir(parents=True, exist_ok=True)
            s1 = out_dir / "sheet_001.jpg"
            s2 = out_dir / "sheet_002.jpg"
            s1.write_bytes(FAKE_JPEG)
            s2.write_bytes(FAKE_JPEG)
            return [s1, s2]

        self.tools.extract_subtitle_sheets.side_effect = fake_sheets
        transcribe.side_effect = lambda path: (
            "ゆみやで学校へ。これは便利だな。マトは忘れずに持っててね。"
            if path.parent.name.startswith("segment_0_") else ""
        )
        ocr_lines.side_effect = [
            ["ジャイアン 前 前", "ぶつかる"],
            ["ぶつかる", "助かった"],
        ]

        response = await self.client.post(
            "/api/video/jobs",
            files={"video": ("doraemon.mp4", b"video")},
            data={"language": "ja", "start_seconds": "0", "end_seconds": "00:40"},
        )
        self.assertEqual(response.status_code, 202, response.text)
        snapshot = await self.settle("/api/video/jobs/" + response.json()["id"])

        self.assertEqual(snapshot["state"], "ready")
        self.assertEqual(snapshot["source"], "screen_ocr")
        self.assertIn("ジャイアン 前 前", snapshot["documents"]["reading"])
        self.assertIn("助かった", snapshot["documents"]["reading"])
        self.assertEqual(snapshot["documents"]["reading"].count("ぶつかる"), 1)
        self.assertNotIn(EMPTY_ASR_PLACEHOLDER, snapshot["documents"]["subtitles"])
        self.assertIn("画面字幕补全", snapshot["notice"])
        self.assertNotIn("未识别到有效语音", snapshot["notice"])

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.video_jobs.extract_video_subtitle_lines")
    @patch("anki_app.video_jobs.transcribe_audio")
    async def test_bilibili_empty_asr_segment_uses_video_stream_for_ocr(self, transcribe, ocr_lines):
        video = Mock(spec=BilibiliVideo)
        video.title = "Doraemon Demo"
        video.duration = 600.0
        video.subtitles_for.return_value = []
        video.has_audio = True
        video.unavailable_subtitles = None
        video.video_stream_source.return_value = (
            "https://cdn.example/720.m4s",
            {"Referer": "https://www.bilibili.com/", "User-Agent": "Mozilla/5.0"},
        )

        @contextmanager
        def fake_open(link, directory, ffmpeg):
            audio = directory / "bilibili.m4a"
            audio.touch()
            video.download_audio.return_value = audio
            yield video

        self.tools.probe.return_value = Video((), Stream(0, "jpn", "", True), 600, has_video=False)
        self.tools.extract_audio.side_effect = lambda _, out, *a, **kw: write_pcm(out, TONE * 50)

        def fake_sheets(source, out_dir, start_sec, end_sec, *, http_headers=None, direct_proxy=False):
            self.assertEqual(source, "https://cdn.example/720.m4s")
            self.assertEqual(http_headers["Referer"], "https://www.bilibili.com/")
            out_dir.mkdir(parents=True, exist_ok=True)
            sheet = out_dir / "sheet_001.jpg"
            sheet.write_bytes(FAKE_JPEG)
            return [sheet]

        self.tools.extract_subtitle_sheets.side_effect = fake_sheets
        transcribe.return_value = ""
        ocr_lines.return_value = ["ねえ ジャイアン", "オレが知るかよ"]

        with patch("anki_app.video_jobs.open_bilibili", side_effect=fake_open):
            response = await self.client.post(
                "/api/video/jobs/bilibili",
                json={"url": LINK, "language": "ja", "start_seconds": 356, "end_seconds": 406},
            )
            self.assertEqual(response.status_code, 202, response.text)
            snapshot = await self.settle("/api/video/jobs/" + response.json()["id"])

        self.assertEqual(snapshot["state"], "ready")
        self.assertIn("ねえ ジャイアン", snapshot["documents"]["reading"])
        self.assertIn("オレが知るかよ", snapshot["documents"]["reading"])
        self.assertIn("画面字幕补全", snapshot["notice"])

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.video_jobs.extract_video_subtitle_lines", return_value=["危ない！"])
    @patch("anki_app.video_jobs.transcribe_audio")
    async def test_bilibili_failed_remote_probe_caches_video_and_retries_detection(self, transcribe, ocr):
        transcribe.return_value = ""
        video = Mock(spec=BilibiliVideo)
        video.title = "Bilingual subtitles"
        video.duration = 145
        video.subtitles_for.return_value = []
        video.has_audio = True
        video.unavailable_subtitles = None
        video.video_stream_source.return_value = ("https://cdn.example/video.m4s", {})

        @contextmanager
        def fake_open(link, directory, ffmpeg):
            audio = directory / "bilibili.m4a"
            audio.touch()
            video.download_audio.return_value = audio
            picture = directory / "bilibili-picture.mp4"
            picture.touch()
            video.download_video.return_value = picture
            yield video

        self.tools.probe.side_effect = lambda path, **kwargs: Video(
            (), Stream(0, "jpn", "", True), 145, has_video=path.suffix == ".mp4",
        )
        self.tools.extract_audio.side_effect = lambda _, out, *a, **kw: write_pcm(out, TONE * 145)

        def fake_sheets(source, directory, start_sec, end_sec, **kwargs):
            if isinstance(source, str):
                raise MediaError("CDN seek failed")
            count = len(list(timed_sheets([], round(start_sec * 1000), round(end_sec * 1000))))
            paths = []
            for number in range(1, count + 1):
                path = directory / f"sheet_{number:03d}.jpg"
                path.write_bytes(FAKE_JPEG)
                paths.append(path)
            return paths

        self.tools.extract_subtitle_sheets.side_effect = fake_sheets
        with patch("anki_app.video_jobs.open_bilibili", side_effect=fake_open):
            response = await self.client.post(
                "/api/video/jobs/bilibili", json={"url": LINK, "language": "ja"},
            )
            self.assertEqual(response.status_code, 202)
            snapshot = await self.settle("/api/video/jobs/" + response.json()["id"])
        self.assertEqual(snapshot["state"], "ready")
        self.assertEqual(snapshot["source"], "screen_ocr")
        self.assertIn("危ない！", snapshot["documents"]["reading"])
        video.download_audio.assert_called_once()
        video.download_video.assert_called_once()
        self.assertEqual(transcribe.call_count, snapshot["total"])

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.video_jobs.extract_video_subtitle_lines", side_effect=ImageOCRError("OCR failed"))
    @patch("anki_app.video_jobs.transcribe_audio")
    async def test_ocr_failure_degrades_gracefully_without_failing_job(self, transcribe, _):
        self.tools.probe.return_value = Video((), Stream(0, "jpn", "", True), 40, has_video=True)
        self.tools.extract_audio.side_effect = lambda _, out, *a, **kw: write_pcm(out, TONE * 40)

        def fake_sheets(source, out_dir, start_sec, end_sec, **kwargs):
            out_dir.mkdir(parents=True, exist_ok=True)
            sheet = out_dir / "sheet_001.jpg"
            sheet.write_bytes(FAKE_JPEG)
            return [sheet]

        self.tools.extract_subtitle_sheets.side_effect = fake_sheets
        transcribe.side_effect = lambda path: (
            "ゆみやで学校へ。これは便利だな。マトは忘れずに持っててね。"
            if path.parent.name.startswith("segment_0_") else ""
        )

        response = await self.client.post(
            "/api/video/jobs",
            files={"video": ("doraemon.mp4", b"video")},
            data={"language": "ja", "start_seconds": "0", "end_seconds": "00:40"},
        )
        self.assertEqual(response.status_code, 202)
        snapshot = await self.settle("/api/video/jobs/" + response.json()["id"])

        self.assertEqual(snapshot["state"], "ready")
        self.assertIn(EMPTY_ASR_PLACEHOLDER, snapshot["documents"]["subtitles"])
        self.assertIn("未识别到有效语音", snapshot["notice"])


if __name__ == "__main__":
    unittest.main()
