import unittest
import wave
from pathlib import Path
from tempfile import TemporaryDirectory

from anki_app.subtitle_timeline import (
    Segment,
    Transcript,
    assemble,
    assess_speech,
    plan_audio,
    screen_matches_speech,
    select_transcript,
)
from anki_app.video_markdown import Cue, merge_overlap
from anki_app.video_media import SAMPLE_RATE, Window, timed_sheets
from tests.audio_fixtures import SILENCE, TONE, write_pcm


def plan_pcm(data: bytes) -> list[Segment]:
    with TemporaryDirectory() as folder:
        path = Path(folder) / "audio.wav"
        write_pcm(path, data)
        with wave.open(str(path), "rb") as stream:
            return plan_audio(stream)


class PlanningTests(unittest.TestCase):
    def test_long_non_integral_tail_has_no_gaps_drift_or_tiny_request(self):
        data = (TONE * 18 + SILENCE + TONE * 9) * 21 + TONE * 21 + TONE[:238]
        plan = plan_pcm(data)
        self.assertGreater(len(plan), 20)
        first = 0
        for segment in plan:
            self.assertEqual(segment.span.start, first)
            self.assertLessEqual(0, segment.audio.start)
            self.assertLessEqual(segment.audio.start, segment.span.start)
            self.assertLessEqual(segment.span.end, segment.audio.end)
            self.assertLessEqual(segment.audio.end, len(data) // 2)
            self.assertLessEqual(segment.audio.end - segment.audio.start, 27 * SAMPLE_RATE)
            self.assertGreaterEqual(segment.span.end - segment.span.start, 9 * SAMPLE_RATE)
            first = segment.span.end
        self.assertEqual(first, len(data) // 2)

    def test_pause_separates_dialogue_without_removing_real_repetitions(self):
        plan = plan_pcm(TONE * 17 + SILENCE + TONE * 21)
        self.assertEqual(len(plan), 2)
        self.assertTrue(17_000 < plan[0].span.end_ms < 18_000)
        self.assertTrue(all(s.span == s.audio for s in plan))
        text = "We need to go back right now."
        results = {i: [assess_speech(text, plan[i], 1234, "en")] for i in (1, 0)}
        cues, _ = assemble(plan, results, "en")
        self.assertEqual([c.text for c in cues], [text, text])
        self.assertEqual((cues[0].start_ms, cues[-1].end_ms), (1234, 40234))

    def test_forced_cut_has_context_but_output_is_disjoint_and_ordered(self):
        plan = plan_pcm(TONE * 41)
        self.assertEqual(plan[0].audio.end - plan[1].audio.start, SAMPLE_RATE)
        results = {
            1: [assess_speech("Good morning! How are you?", plan[1], 0, "en")],
            0: [assess_speech("I said good morning.", plan[0], 0, "en")],
        }
        cues, _ = assemble(plan, results, "en")
        self.assertEqual([c.text for c in cues], ["I said good morning.", "How are you?"])
        self.assertEqual(cues[0].end_ms, cues[1].start_ms)
        self.assertEqual(merge_overlap("今日は、いい天気です。", "いい天気です！出かけよう。", "ja"), "出かけよう。")

    def test_negative_vad_does_not_discard_quiet_audio(self):
        quiet = plan_pcm(b"\x01\x00" * SAMPLE_RATE * 14)
        self.assertFalse(quiet[0].silent)
        self.assertTrue(plan_pcm(SILENCE * 14)[0].silent)
        self.assertEqual(plan_pcm(b""), [])


class TranscriptTests(unittest.TestCase):
    def setUp(self):
        span = Window(0, SAMPLE_RATE * 20)
        self.segment = Segment(span, span, 18, False)

    def test_speech_density_uses_active_time_and_preserves_unrelated_speech(self):
        sparse = assess_speech("I saw the last train.", self.segment, 0, "en")
        self.assertTrue(sparse.uncertain)
        quiet = Segment(self.segment.span, self.segment.audio, 3, False)
        self.assertFalse(assess_speech(sparse.cue.text, quiet, 0, "en").uncertain)
        ad = Transcript(Cue(0, 20000, "Join us for another episode next week."), "screen")
        self.assertEqual(select_transcript(sparse, [ad], "en"), [sparse])
        fuller = Transcript(Cue(0, 20000, "I saw the last train pass through the station."), "screen")
        self.assertEqual(select_transcript(sparse, [fuller], "en"), [fuller])

    def test_japanese_captions_recover_wrong_language(self):
        sparse = assess_speech("暗卫模组。", self.segment, 0, "ja")
        self.assertEqual(sparse.source, "missing")
        self.assertEqual(sparse.cue.text, "")
        visual = Transcript(Cue(0, 20000, "ゆみやで学校へ。はい、もしもし。"), "screen")
        self.assertEqual(select_transcript(sparse, [visual], "ja"), [visual])
        self.assertEqual(select_transcript(sparse, [], "ja"), [sparse])

    def test_uncertain_speech_can_use_matching_original_captions_despite_recognition_errors(self):
        speech = Transcript(Cue(0, 20000, "ちこくだ！急ごなきゃ。え、え、え、え、あ、あ、あれ、のびただ。うん？のび太くん。"), "speech", True)
        visual = [
            Transcript(Cue(0, 10000, "遅刻だ。急がなきゃ。あれ のび太だ。"), "screen"),
            Transcript(Cue(10000, 20000, "あれ のび太だ。のび太くーん 朝ご飯だよ。"), "screen"),
        ]
        self.assertEqual(select_transcript(speech, visual, "ja"), visual)
        unrelated = [Transcript(Cue(0, 20000, "電車に乗って、明日は京都へ旅行します。"), "screen")]
        self.assertEqual(select_transcript(speech, unrelated, "ja"), [speech])

        english = Transcript(Cue(0, 20000, "I wanted to take the train to the city center."), "speech", True)
        caption = [Transcript(Cue(0, 20000, "I want to take the train to the city centre."), "screen")]
        self.assertEqual(select_transcript(english, caption, "en"), caption)

    def test_matching_screen_replaces_confident_homophone_asr_even_with_silent_sheet(self):
        speech = Transcript(Cue(0, 20000, "どうなってんだ？実際にタランブル！何時だと思ったんだ？"), "speech", False)
        visual = [
            Transcript(Cue(0, 10000, ""), "missing"),
            Transcript(Cue(10000, 20000, "どうなってんだ。実に たるんどる。何時だと思っとるんだ。"), "screen"),
        ]
        self.assertTrue(screen_matches_speech(speech, visual, "ja"))
        # Without prefer_matching_screen, confident ASR is preserved; with it, verified captions win.
        self.assertEqual(select_transcript(speech, visual, "ja"), [speech])
        self.assertEqual(select_transcript(speech, visual, "ja", prefer_matching_screen=True), visual)
        unrelated = [Transcript(Cue(10000, 20000, "明日の天気は晴れ時々曇りでしょう。"), "screen")]
        self.assertFalse(screen_matches_speech(speech, unrelated, "ja"))
        self.assertEqual(select_transcript(speech, unrelated, "ja", prefer_matching_screen=True), [speech])

    def test_rejects_chinese_asr_and_keeps_valid_japanese_clauses(self):
        chinese = "别别别别别！你个妈，全部扛来点掉！你快把棍子改了。来了。"
        result = assess_speech(chinese, self.segment, 0, "ja")
        self.assertEqual(result.source, "missing")
        self.assertEqual(result.cue.text, "")
        mixed = assess_speech("危ない！" + chinese + "早く逃げろ！", self.segment, 0, "ja")
        self.assertEqual(mixed.cue.text, "危ない！早く逃げろ！")
        self.assertTrue(mixed.uncertain)
        real = assess_speech("大丈夫。了解。出発！", self.segment, 0, "ja")
        self.assertEqual(real.cue.text, "大丈夫。了解。出発！")

    def test_persistent_screen_captions_and_small_gaps(self):
        caption = "This entire sentence is still visible when the next sheet starts."
        self.assertEqual(merge_overlap(caption, caption + " Next.", "en", screen=True), "Next.")
        self.assertEqual(merge_overlap("はい。", "はい。出発だ。", "ja", screen=True), "出発だ。")
        self.assertEqual(merge_overlap("はい。", "はい。出発だ。", "ja"), "はい。出発だ。")
        self.assertEqual(merge_overlap("止まれ。ダメだ～。", "ダメだ〜。危なーい。", "ja", screen=True), "危なーい。")
        screen = [
            Transcript(Cue(0, 10000, "Welcome."), "screen"),
            Transcript(Cue(10000, 11000, ""), "missing"),
            Transcript(Cue(11000, 20000, "Let's go."), "screen"),
        ]
        _, notices = assemble([self.segment], {0: screen}, "en")
        self.assertNotIn("00:00 – 00:20", notices[0])
        self.assertIn("00:10 – 00:11", notices[1])

    def test_partial_ocr_marks_only_the_missing_sheet_and_resets_overlap(self):
        paths = [Path("sheet_001.jpg"), Path("sheet_003.jpg")]
        times = list(timed_sheets(paths, 356000, 381020))
        self.assertEqual(times, [
            (356000, 366000, paths[0]), (366000, 376000, None), (376000, 381020, paths[1]),
        ])
        screen = [
            Transcript(Cue(start, end, "See you soon." if path else ""), "screen" if path else "missing")
            for start, end, path in times
        ]
        span = Window(0, round(25.02 * SAMPLE_RATE))
        plan = [Segment(span, span, 15, False)]
        empty = assess_speech("", plan[0], 356000, "en")
        cues, notices = assemble(plan, {0: select_transcript(empty, screen, "en")}, "en")
        self.assertEqual([c.text for c in cues], ["See you soon.", "", "See you soon."])
        self.assertIn("06:06 – 06:16", notices[-1])
        self.assertNotIn("06:06 – 06:16", notices[0])
