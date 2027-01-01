import io
import json
import math
import os
import re
import sqlite3
import unittest
import wave
import zipfile
from array import array
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock, patch

import httpx

from anki_app.audio_cache import AudioCache, AudioCacheError, card_audio_texts
from anki_app.japanese_pitch import Accent, check_pitch, parse_accent
from anki_app.speech_quality import UnusableClip, speech_window
from anki_app.anki_csv import validate_template
from anki_app.cards import Card
from anki_app.deepseek import SpeechError, synthesize_speech
from anki_app.main import app
from anki_app.voicevox import synthesize_headword


def sample_wav(samples=b"\0\0" * 240):
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
        wav.writeframes(samples)
    return output.getvalue()


def english_card():
    return Card(entry="slow down", example="Slow down a little.", focus="Slow down", meaning="放慢脚步")


def japanese_card():
    return Card(language="ja", entry="気付く", entry_reading="気付[きづ]く", pitch="②（中高型）",
                example="新しいことに気付いた。", example_reading="新[あたら]しいことに気付[きづ]いた。",
                focus="気付いた", meaning="察觉到")


class VoicevoxTests(unittest.TestCase):
    def test_passes_explicit_accent_to_mora_data_and_synthesizes_updated_query(self):
        client_type = httpx.Client
        moras = [{"text": "ア", "pitch": 5.0}, {"text": "メ", "pitch": 5.1}]
        for drop, expected in [(1, 1), (0, 2), (None, None)]:
            with self.subTest(drop=drop):
                paths = []
                wav = sample_wav()

                def handle(request):
                    paths.append(request.url.path)
                    self.assertEqual(request.url.params["speaker"], "10005")
                    if request.url.path == "/audio_query":
                        self.assertEqual(request.url.params["text"], "あめ")
                        return httpx.Response(200, json={"accent_phrases": [{"moras": moras, "accent": 2}]})
                    payload = json.loads(request.content)
                    if request.url.path == "/mora_data":
                        self.assertEqual(payload[0]["accent"], expected)
                        payload[0]["moras"][0]["pitch"] = 5.5
                        return httpx.Response(200, json=payload)
                    self.assertFalse(payload["outputStereo"])
                    self.assertEqual(payload["outputSamplingRate"], 24000)
                    self.assertEqual(payload["accent_phrases"][0]["moras"][0]["pitch"], 5.0 if drop is None else 5.5)
                    return httpx.Response(200, content=wav)

                transport = httpx.MockTransport(handle)
                with patch("anki_app.voicevox.httpx.Client", side_effect=lambda **kw: client_type(transport=transport, **kw)):
                    accent = None if drop is None else Accent(2, drop)
                    self.assertEqual(synthesize_headword("あめ", "stella", accent), wav)
                steps = ["/mora_data"] if drop is not None else []
                self.assertEqual(paths, ["/audio_query", *steps, "/synthesis"])


class AudioCacheTests(unittest.TestCase):
    def test_slow_synthesis_does_not_block_unrelated_cached_word(self):
        started, resume = Event(), Event()

        def record(text, *args):
            if text == "slow":
                started.set()
                resume.wait(5)
            return b"clip"

        with TemporaryDirectory() as folder, patch("anki_app.audio_cache._generate_clip", record):
            cache = AudioCache(Path(folder))
            ready = cache.generate_card(Card(entry="ready"), "stella", "ffmpeg")
            with ThreadPoolExecutor(max_workers=2) as executor:
                slow = executor.submit(cache.generate_card, Card(entry="slow"), "stella", "ffmpeg")
                try:
                    self.assertTrue(started.wait(2))
                    cached = executor.submit(cache.generate_card, Card(entry="ready"), "stella", None)
                    self.assertEqual(cached.result(timeout=2), ready)
                finally:
                    resume.set()
                slow.result()

    def test_tokyo_accent_parses_moras_and_ignores_uncertain_labels(self):
        self.assertEqual(parse_accent("きょうしつ", "０（平板型）"), Accent(4, 0))
        self.assertEqual(parse_accent("キャンプ", "①（頭高型）"), Accent(3, 1))
        self.assertEqual(parse_accent("コーヒー", "③"), Accent(4, 3))
        self.assertEqual(parse_accent("がっこう", "0"), Accent(4, 0))
        for pitch in ("未确认", "⓪ / ①", "③", "②（中高型）", ""):
            self.assertIsNone(parse_accent("あめ", pitch))

    def test_pitch_detection_leaves_matching_audio_and_rejects_strong_inversion(self):
        def samples(first, second):
            return memoryview(array("h", (
                round(6000 * math.sin(2 * math.pi * hz * i / 24000))
                for hz in (first, second) for i in range(4800)
            )))

        check_pitch(samples(220, 220), 24000, Accent(2, 1))
        check_pitch(samples(250, 200), 24000, Accent(2, 1))
        check_pitch(samples(0, 0), 24000, Accent(2, 1))
        with self.assertRaisesRegex(UnusableClip, "音高"):
            check_pitch(samples(200, 290), 24000, Accent(2, 1))
        with self.assertRaisesRegex(UnusableClip, "音高"):
            check_pitch(samples(290, 200), 24000, Accent(2, 0))

    @patch("anki_app.audio_cache._generate_voicevox")
    def test_legacy_clip_stays_available_until_new_generation_succeeds(self, record):
        with TemporaryDirectory() as folder:
            cache = AudioCache(Path(folder))
            card = japanese_card()
            old = cache._filename("きづく", "ja", "stella", Accent(3, 2))
            (cache.folder / old).write_bytes(b"original")
            self.assertEqual(cache.lookup_card(card, "stella", include_example=False), ({"entry": old}, ["entry"]))
            record.side_effect = [AudioCacheError("failed"), b"new"]
            with self.assertRaises(AudioCacheError):
                cache.generate_card(card, "stella", "ffmpeg", include_example=False)
            self.assertEqual(cache.card_status(card, "stella")["entry"], old)
            fresh = cache.generate_card(card, "stella", "ffmpeg", include_example=False)
            self.assertNotEqual(fresh["entry"], old)
            self.assertEqual(cache.lookup_card(card, "stella", include_example=False), (fresh, []))
            self.assertEqual(cache.generate_card(card, "stella", None, include_example=False), fresh)
            self.assertEqual(record.call_count, 2)

    @patch("anki_app.audio_cache._to_mp3", return_value=b"audio")
    @patch("anki_app.audio_cache.synthesize_speech", return_value=b"example wav")
    @patch("anki_app.audio_cache.synthesize_headword", return_value=b"word wav")
    def test_homophones_use_separate_entry_clips_but_share_the_same_example(self, voicevox, speak, encode):
        with TemporaryDirectory() as folder:
            cache = AudioCache(Path(folder))
            card = Card(language="ja", entry="雨", entry_reading="雨[あめ]", pitch="①", example="あめです。")
            rain = cache.generate_card(card, "stella", "ffmpeg")
            voicevox.assert_called_once_with("あめ", "stella", Accent(2, 1))
            self.assertEqual(encode.call_args_list[0].args[0], b"word wav")
            card.entry, card.entry_reading, card.pitch = "飴", "飴[あめ]", "⓪（平板型）"
            self.assertEqual(cache.card_status(card, "stella"), {"entry": None, "example": rain["example"]})
            candy = cache.generate_card(card, "stella", "ffmpeg")
            self.assertNotEqual(candy["entry"], rain["entry"])
            voicevox.assert_called_with("あめ", "stella", Accent(2, 0))
            speak.assert_called_once_with("あめです。", "stella")
            card.pitch = "0"
            self.assertEqual(cache.card_status(card, "stella"), candy)

    def test_speech_cues_omitted_without_losing_real_words_or_edited_kana(self):
        card = japanese_card()
        card.example = "笑った（笑）。"
        card.example_reading = "笑[わら]った（笑[わらい]）。"
        self.assertEqual(card_audio_texts(card)["example"], "わらった。")
        self.assertEqual(card.example, "笑った（笑）。")
        card.example = "学校へ行く。"
        self.assertEqual(card_audio_texts(card)["example"], "がっこうへいく。")
        card.entry, card.entry_reading = "私", "私[わたくし]"
        self.assertEqual(card_audio_texts(card)["entry"], "わたくし")
        card.example = "学校（がっこう）へ。"
        card.example_reading = "学校[がっこう]（がっこう）へ。"
        self.assertEqual(card_audio_texts(card)["example"], "がっこうへ。")
        self.assertEqual(card_audio_texts(Card(example="Go [laughter] now!!"))["example"], "Go now!")

    def test_speech_window_leaves_margin_and_rejects_silence_extra_bursts_and_overlong_audio(self):
        silence = bytes(48000)
        tone = (b"\x00\x10" * 20 + b"\x00\xf0" * 20) * 300
        start, end = speech_window(sample_wav(silence + tone + silence), "きづく")
        self.assertAlmostEqual(start, .86)
        self.assertAlmostEqual(end, 1.68)
        for samples in [silence, tone + silence + tone, tone * 7]:
            with self.assertRaises(UnusableClip):
                speech_window(sample_wav(samples), "きづく")
        phrase = tone[:9600] + silence[:3840] + tone[:9600]
        echo = sample_wav(phrase + silence[:9600] + phrase)
        with self.assertRaisesRegex(UnusableClip, "重复朗读"):
            speech_window(echo, "きづく")
        speech_window(echo, "いろいろ")

    @patch("anki_app.audio_cache.subprocess.run", return_value=Mock(stdout=b"clean clip"))
    @patch("anki_app.audio_cache.synthesize_speech")
    def test_only_retry_rejected_clip_once_and_leave_existing_audio_intact(self, synthesize, ffmpeg):
        silent = sample_wav(bytes(48000))
        tone = sample_wav((b"\x00\x10" * 20 + b"\x00\xf0" * 20) * 300)
        synthesize.side_effect = [silent, tone, silent, silent]
        with TemporaryDirectory() as folder:
            cache = AudioCache(Path(folder))
            card = Card(entry="hello")
            original = cache.generate_card(card, "stella", "ffmpeg", include_example=False)
            self.assertEqual(synthesize.call_count, 2)
            command = ffmpeg.call_args.args[0]
            self.assertEqual(command[command.index("-b:a") + 1], "128k")
            self.assertRegex(command[command.index("-af") + 1], r"^atrim=start=[0-9.]+:end=[0-9.]+$")
            with self.assertRaisesRegex(AudioCacheError, "自动重试一次"):
                cache.generate_card(card, "stella", "ffmpeg", regenerate="entry")
            self.assertEqual(synthesize.call_count, 4)
            self.assertEqual(ffmpeg.call_count, 1)
            self.assertEqual(cache.card_status(card, "stella", include_example=False), original)
            self.assertEqual(cache.media_path(original["entry"]).read_bytes(), b"clean clip")

    @patch("anki_app.audio_cache._to_mp3", return_value=b"ID3-mock-audio")
    @patch("anki_app.audio_cache.synthesize_speech", return_value=b"wav")
    @patch("anki_app.audio_cache.synthesize_headword", return_value=b"wav")
    def test_caches_by_spoken_text_language_and_voice(self, voicevox, synthesize, convert):
        with TemporaryDirectory() as folder:
            cache = AudioCache(Path(folder))
            card = japanese_card()
            self.assertEqual(card_audio_texts(card), {"entry": "きづく", "example": "あたらしいことにきづいた。"})
            with ThreadPoolExecutor(max_workers=2) as executor:
                results = list(executor.map(lambda _: cache.generate_card(card, "stella", "ffmpeg"), range(2)))
            self.assertEqual(results[0], results[1])
            self.assertEqual(synthesize.call_count, 1)
            self.assertEqual(voicevox.call_count, 1)
            self.assertEqual(convert.call_count, 2)
            self.assertEqual(cache.card_status(card, "tide"), {"entry": None, "example": None})
            self.assertEqual(cache.generate_card(card, "stella", None), results[0])
            card.entry = "覚える"
            card.entry_reading = "覚[おぼ]える"
            self.assertEqual(cache.card_status(card, "stella"), {"entry": None, "example": results[0]["example"]})
            cache.generate_card(card, "stella", "ffmpeg")
            self.assertEqual(synthesize.call_count, 1)
            self.assertEqual(voicevox.call_count, 2)
            self.assertIsNone(cache.media_path("../.env"))

    @patch("anki_app.audio_cache._to_mp3", return_value=b"ID3-mock-audio")
    @patch("anki_app.audio_cache.synthesize_speech")
    def test_partial_generation_is_reusable_after_retry(self, synthesize, _):
        with TemporaryDirectory() as folder:
            cache = AudioCache(Path(folder))
            card = english_card()
            synthesize.side_effect = [b"wav", SpeechError("timeout", retryable=True), b"wav"]
            with self.assertRaises(SpeechError):
                cache.generate_card(card, "stella", "ffmpeg")
            partial = cache.card_status(card, "stella")
            self.assertIsNotNone(partial["entry"])
            self.assertIsNone(partial["example"])
            done = cache.generate_card(card, "stella", "ffmpeg")
            self.assertEqual(done["entry"], partial["entry"])
            self.assertIsNotNone(done["example"])
            self.assertEqual(synthesize.call_count, 3)
            self.assertEqual(len(list(Path(folder).glob("*.tmp"))), 0)

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.deepseek.httpx.post")
    def test_tts_request_uses_selected_voice_and_wav_format(self, post):
        wav = sample_wav()
        post.return_value = httpx.Response(200, content=wav, request=httpx.Request("POST", "https://api.deepseek.com/v1/tools/tts"))
        self.assertEqual(synthesize_speech("きづく", "tide"), wav)
        self.assertEqual(post.call_args.kwargs["json"], {"text": "きづく", "voice_id": "tide", "format": "wav", "filter_markdown": False})
        post.return_value = httpx.Response(200, content=b"not audio", request=httpx.Request("POST", "https://api.deepseek.com/v1/tools/tts"))
        with self.assertRaises(SpeechError):
            synthesize_speech("slow down")


class AudioRouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cache = AudioCache(Path(folder.name))
        self.enterContext(patch("anki_app.main.audio_cache", self.cache))
        self.enterContext(patch("anki_app.main.video_jobs.media_tools", return_value=Mock(ffmpeg="ffmpeg")))
        self.enterContext(patch("anki_app.audio_cache.synthesize_speech", return_value=b"wav"))
        self.voicevox = self.enterContext(patch("anki_app.audio_cache.synthesize_headword", return_value=b"wav"))
        self.enterContext(patch("anki_app.audio_cache._to_mp3", return_value=b"ID3-mock-audio"))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")
        self.addAsyncCleanup(self.client.aclose)

    async def test_rerecord_only_one_clip_with_new_media_name_in_preview_and_package(self):
        payload = {"card": japanese_card().model_dump()}
        old = (await self.client.post("/api/audio/generate", json=payload)).json()
        with patch("anki_app.audio_cache.synthesize_speech") as speak:
            invalid = await self.client.post("/api/audio/generate", json={
                **payload, "regenerate": "example", "include_example": False,
            })
            self.assertEqual(invalid.status_code, 400)
            with patch("anki_app.audio_cache._to_mp3", return_value=b"new clip"):
                new = (await self.client.post("/api/audio/generate", json={**payload, "regenerate": "example"})).json()
            speak.assert_called_once_with("あたらしいことにきづいた。", "stella")
            self.assertEqual(new["entry"], old["entry"])
            self.assertNotEqual(new["example"], old["example"])
            self.assertEqual((await self.client.post("/api/audio/generate", json=payload)).json(), new)
            self.assertEqual(speak.call_count, 1)
        preview = (await self.client.post("/api/preview", json=payload["card"])).json()
        self.assertEqual(preview["audio"], new)
        self.assertNotIn("<rt>", preview["front"])
        package = await self.client.post("/api/export/apkg", json={"cards": [payload["card"]]})
        with zipfile.ZipFile(io.BytesIO(package.content)) as archive:
            media = {name: archive.read(key) for key, name in json.loads(archive.read("media")).items()}
            self.assertEqual(media, {new["entry"]: b"ID3-mock-audio", new["example"]: b"new clip"})

    async def test_entry_only_skips_synthesis_and_excludes_cached_example_from_export(self):
        card = japanese_card().model_dump()
        with patch("anki_app.main.api_key", return_value=""), patch("anki_app.audio_cache.synthesize_speech") as speech:
            response = await self.client.post("/api/audio/generate", json={"card": card, "include_example": False})
            speech.assert_not_called()
            self.voicevox.assert_called_once_with("きづく", "stella", Accent(3, 2))
            self.assertEqual(set(response.json()), {"entry"})
        both = (await self.client.post("/api/audio/generate", json={"card": card})).json()
        self.assertTrue(both["example"])
        preview = await self.client.post("/api/preview?include_example=false", json=card)
        self.assertEqual(preview.json()["audio"], {"entry": both["entry"]})
        package = await self.client.post("/api/export/apkg", json={"cards": [card], "include_example": False})
        self.assertEqual(package.headers["X-Audio-Missing"], "0")
        self.assertEqual(package.headers["X-Audio-Count"], "1")
        with zipfile.ZipFile(io.BytesIO(package.content)) as archive:
            self.assertEqual(json.loads(archive.read("media")), {"0": both["entry"]})

    async def test_generate_preview_and_play_cached_audio(self):
        card = english_card().model_dump()
        preview = await self.client.post("/api/preview", json=card)
        self.assertEqual(preview.json()["audio"], {"entry": None, "example": None})
        generated = await self.client.post("/api/audio/generate", json={"card": card, "voice_id": "stella"})
        self.assertEqual(generated.status_code, 200)
        audio = generated.json()
        response = await self.client.get("/api/audio/" + audio["entry"])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], "audio/mpeg")
        self.assertEqual(response.content, b"ID3-mock-audio")
        metadata = await self.client.head("/api/audio/" + audio["entry"])
        self.assertEqual(metadata.status_code, 200)
        self.assertEqual(metadata.headers["content-length"], str(len(response.content)))
        self.assertEqual(metadata.content, b"")
        preview = await self.client.post("/api/preview", json=card)
        self.assertEqual(preview.json()["audio"], audio)
        other_voice = await self.client.post("/api/preview?voice_id=tide", json=card)
        self.assertEqual(other_voice.json()["audio"], {"entry": None, "example": None})
        changed = await self.client.post("/api/preview", json={**card, "example": "Slow down now."})
        self.assertEqual(changed.json()["audio"], {"entry": audio["entry"], "example": None})
        self.assertEqual((await self.client.get("/api/audio/unknown.mp3")).status_code, 404)

    async def test_apkg_contains_both_language_templates_with_matching_media(self):
        cards = [english_card(), japanese_card()]
        expected_audio = {}
        for card in cards:
            result = await self.client.post("/api/audio/generate", json={"card": card.model_dump(), "voice_id": "stella"})
            self.assertEqual(result.status_code, 200)
            expected_audio[card.entry] = [result.json()["entry"], result.json()["example"]]
        response = await self.client.post("/api/export/apkg", json={"cards": [*map(Card.model_dump, cards), cards[0].model_dump()]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["X-Duplicate-Cards"], "1")
        self.assertEqual(response.headers["X-Audio-Count"], "4")
        self.assertEqual(response.headers["X-Audio-Missing"], "0")
        self.assertIn(".apkg", response.headers["Content-Disposition"])
        with zipfile.ZipFile(io.BytesIO(response.content)) as package, TemporaryDirectory() as folder:
            manifest = json.loads(package.read("media"))
            self.assertEqual(len(manifest), 4)
            for key in manifest:
                self.assertEqual(package.read(key), b"ID3-mock-audio")
            path = Path(folder) / "collection.anki2"
            path.write_bytes(package.read("collection.anki2"))
            with closing(sqlite3.connect(path)) as db:
                notes = db.execute("SELECT sfld, flds FROM notes").fetchall()
                models, decks = map(json.loads, db.execute("SELECT models, decks FROM col").fetchone())
                self.assertEqual(len(notes), 2)
                self.assertEqual(db.execute("SELECT count(*) FROM cards").fetchone()[0], 2)
                self.assertTrue(any(model["name"] == "日语材料卡片 v2" for model in models.values()))
                self.assertTrue(any(deck["name"] == "英语材料整理" for deck in decks.values()))
            for entry, fields in notes:
                front, back = fields.split("\x1f")
                self.assertNotIn("[sound:", front)
                self.assertEqual(re.findall(r"\[sound:([^\]]+)\]", back), expected_audio[entry])
                if entry == cards[1].entry:
                    word_file, sentence_file = map(re.escape, expected_audio[entry])
                    right_column = r'<span style="[^"]*justify-content:flex-end;[^"]*">'
                    self.assertRegex(back, rf'②</span></span>{right_column}\[sound:{word_file}\]</span></span></div><hr')
                    self.assertRegex(back, rf'いた</b>。</span>{right_column}\[sound:{sentence_file}\]</span></span></div>')
                    self.assertIn("VOICEVOX Nemo", back)
            text = "".join(fields for _, fields in notes)
            self.assertEqual(set(re.findall(r"\[sound:([^\]]+)\]", text)), set(manifest.values()))
            self.assertIn("<ruby>気<rt>き</rt></ruby><ruby>付<rt>づ</rt></ruby>く", text)

        partial = await self.client.post("/api/export/apkg", json={"cards": [cards[0].model_dump()], "voice_id": "tide"})
        self.assertEqual(partial.headers["X-Audio-Count"], "0")
        self.assertEqual(partial.headers["X-Audio-Missing"], "2")
        csv = await self.client.post("/api/export", json={"cards": [cards[1].model_dump()]})
        validate_template(csv.content, "ja")
        self.assertNotIn(b"[sound:", csv.content)

    async def test_target_deck_and_wechat_transfer_zip(self):
        card = english_card().model_dump()
        await self.client.post("/api/audio/generate", json={"card": card})
        payload = {"cards": [card], "deck_name": "phrases"}
        response = await self.client.post("/api/export/apkg?transfer_zip=true", json=payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], "application/zip")
        self.assertEqual(response.headers["X-Audio-Count"], "2")
        with zipfile.ZipFile(io.BytesIO(response.content)) as transfer:
            members = transfer.namelist()
            self.assertEqual(len(members), 1)
            self.assertRegex(members[0], r"^anki-en-[0-9a-f]{8}\.apkg$")
            package_bytes = transfer.read(members[0])

        with zipfile.ZipFile(io.BytesIO(package_bytes)) as package, TemporaryDirectory() as folder:
            self.assertEqual(len(json.loads(package.read("media"))), 2)
            path = Path(folder) / "collection.anki2"
            path.write_bytes(package.read("collection.anki2"))
            with closing(sqlite3.connect(path)) as db:
                decks = json.loads(db.execute("SELECT decks FROM col").fetchone()[0])
                did = db.execute("SELECT did FROM cards").fetchone()[0]
                self.assertEqual(decks[str(did)]["name"], "phrases")
                self.assertFalse(any(deck["name"] == "英语材料整理" for deck in decks.values()))

        japanese = await self.client.post("/api/export/apkg", json={"cards": [japanese_card().model_dump()], "deck_name": "日本語::単語"})
        self.assertEqual(japanese.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(japanese.content)) as package, TemporaryDirectory() as folder:
            path = Path(folder) / "collection.anki2"
            path.write_bytes(package.read("collection.anki2"))
            with closing(sqlite3.connect(path)) as db:
                deck = json.loads(db.execute("SELECT decks FROM col").fetchone()[0])
                did = db.execute("SELECT did FROM cards").fetchone()[0]
                self.assertEqual(deck[str(did)]["name"], "日本語::単語")
        invalid = await self.client.post("/api/export/apkg", json={"cards": [card], "deck_name": "  "})
        self.assertEqual(invalid.status_code, 400)

    async def test_audio_status_reports_cached_missing_and_shared_clip_keys(self):
        first = japanese_card().model_dump()
        second = {
            **first,
            "entry": "覚える",
            "entry_reading": "覚[おぼ]える",
            "pitch": "③",
        }
        initial = await self.client.post("/api/audio/status", json={"cards": [first, second]})
        self.assertEqual(initial.status_code, 200, initial.text)
        items = initial.json()["items"]
        self.assertEqual(items[0]["missing"], ["entry", "example"])
        self.assertEqual(items[1]["missing"], ["entry", "example"])
        self.assertNotEqual(items[0]["keys"]["entry"], items[1]["keys"]["entry"])
        self.assertEqual(items[0]["keys"]["example"], items[1]["keys"]["example"])

        # Generate only entry for the first card and example once (shared by both).
        with patch("anki_app.audio_cache.synthesize_speech", return_value=b"wav") as speak:
            entry_only = await self.client.post("/api/audio/generate", json={"card": first, "part": "entry"})
            self.assertEqual(entry_only.status_code, 200)
            self.assertIsNotNone(entry_only.json()["entry"])
            self.assertIsNone(entry_only.json()["example"])
            # Repeating part="entry" hits cache without re-synthesizing.
            cached_repeat = await self.client.post("/api/audio/generate", json={"card": first, "part": "entry"})
            self.assertEqual(cached_repeat.json(), entry_only.json())
            speak.assert_not_called()
            self.voicevox.assert_called_once_with("きづく", "stella", Accent(3, 2))

            example_only = await self.client.post("/api/audio/generate", json={"card": first, "part": "example"})
            self.assertEqual(example_only.status_code, 200)
            self.assertIsNotNone(example_only.json()["example"])
            speak.assert_called_once_with("あたらしいことにきづいた。", "stella")

        updated = (await self.client.post("/api/audio/status", json={"cards": [first, second]})).json()["items"]
        self.assertEqual(updated[0]["missing"], [])
        self.assertEqual(updated[0]["audio"], example_only.json())
        self.assertEqual(updated[1]["missing"], ["entry"])
        self.assertEqual(updated[1]["audio"]["example"], example_only.json()["example"])

        entry_only_status = (
            await self.client.post("/api/audio/status", json={"cards": [first, second], "include_example": False})
        ).json()["items"]
        self.assertEqual(entry_only_status[0]["missing"], [])
        self.assertEqual(set(entry_only_status[0]["audio"]), {"entry"})
        self.assertEqual(entry_only_status[1]["missing"], ["entry"])

        # Invalid part combinations are rejected.
        bad_part = await self.client.post(
            "/api/audio/generate", json={"card": first, "part": "example", "include_example": False},
        )
        self.assertEqual(bad_part.status_code, 400)
        conflict = await self.client.post(
            "/api/audio/generate", json={"card": first, "regenerate": "entry", "part": "example"},
        )
        self.assertEqual(conflict.status_code, 400)


if __name__ == "__main__":
    unittest.main()
