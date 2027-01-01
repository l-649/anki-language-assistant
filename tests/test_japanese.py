import asyncio
import csv
import io
import json
import os
import sqlite3
import unittest
import zipfile
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import httpx

from anki_app.anki_csv import render_card, validate_template
from anki_app.cards import Card, JapaneseGeneratedFields
from anki_app.japanese_pitch import headword_accent
from anki_app.main import DEFAULT_TEMPLATE, JAPANESE_TEMPLATE, PROJECT_DIR, app
from anki_app.markdown_source import extract_candidates
from anki_app.subtitle_library import SubtitleLibrary
from anki_app.video_jobs import VideoJobs
from anki_app.video_media import MediaTools, Stream, Video
from anki_app.bilibili import BilibiliVideo, _ExtractorLog
from anki_app.video_markdown import Cue, merge_overlap


JAPANESE_FIELDS = {
    "id": 1,
    "entry": "気付く",
    "pitch": "②（中高型）",
    "part_of_speech": "五段动词；自动词",
    "meaning": "注意到；察觉到；意识到。",
    "entry_reading": "気付[きづ]く",
    "example_reading": "誰[だれ]もが気付[きづ]かぬうちに",
    "inflection": "気付[きづ]く → 気付[きづ]かぬ（未然形＋「ぬ」；书面/文学性的否定，相当于「気付かない」）",
    "translation": "每个人都在不知不觉间……",
}


def completion(content):
    return httpx.Response(
        200,
        request=httpx.Request("POST", "https://api.deepseek.com/chat/completions"),
        json={"choices": [{"message": {"content": content}, "finish_reason": "stop"}]},
    )


class JapaneseTests(unittest.IsolatedAsyncioTestCase):
    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.deepseek.httpx.post")
    async def test_generated_readings_checked_before_saving_and_exporting(self, post):
        candidate = extract_candidates("四月一日に**学校**へ行った。", "ja")[0]
        fields = dict(JAPANESE_FIELDS, entry="学校", entry_reading="学校[がこう]",
                      example_reading="四月[よんがつ]一日[いちにち]に学校へ行[おこな]った。")
        post.return_value = completion(json.dumps({"cards": [fields]}))
        response = await self.client.post("/api/generate", json={"candidates": [candidate.model_dump()]})
        card = response.json()[0]
        self.assertEqual(card["entry_reading"], "学校[がっこう]")
        self.assertEqual(card["example_reading"], "四月[しがつ]一日[ついたち]に学校[がっこう]へ行[い]った。")
        self.assertEqual(post.call_count, 1)

    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")
        self.addAsyncCleanup(self.client.aclose)

    async def test_japanese_mode_selects_template_and_card_fields(self):
        self.client.cookies.set("anki-language", "ja")
        for path in ("/", "/translate", "/image", "/anki", "/video/library"):
            response = await self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertIn('data-learning-language="ja"', response.text)
            self.assertIn("翻译与整理", response.text)
            if path == "/translate":
                self.assertIn("中文翻译", response.text)
                self.assertIn("直接粘贴", response.text)
            self.assertIn("语言学习助手", response.text)
        page = await self.client.get("/anki")
        self.assertIn('name="pitch"', page.text)
        self.assertIn('name="entry_reading"', page.text)
        self.assertIn('name="inflection"', page.text)
        self.assertIn('name="loanword_origin"', page.text)

        source = {"markdown": ("lesson.md", "誰もが**気付かぬ**うちに。次の文です。")}
        response = await self.client.post("/api/extract", files=source, data={"language": "ja"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["template_name"], JAPANESE_TEMPLATE.name)
        candidate = response.json()["candidates"][0]
        self.assertEqual((candidate["language"], candidate["term"], candidate["example"]), ("ja", "気付かぬ", "誰もが気付かぬうちに。"))
        wrong = await self.client.post("/api/extract", files={**source, "template": (DEFAULT_TEMPLATE.name, DEFAULT_TEMPLATE.read_bytes())}, data={"language": "ja"})
        self.assertEqual(wrong.status_code, 400)
        self.assertIn("日语模板", wrong.json()["detail"])

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.deepseek.httpx.post")
    async def test_loanword_origin_on_back_only_in_preview_csv_and_package(self, post):
        candidate = extract_candidates("家で**リラックスした**。", "ja")[0]
        fields = dict(JAPANESE_FIELDS, entry="リラックスする", entry_reading="リラックスする",
                      focus=candidate.term, part_of_speech="サ变动词", meaning="放松（源自英语 relax）",
                      loanword_origin="relax", example_reading="家[いえ]でリラックスした。",
                      inflection="する → した（过去式）", translation="在家放松了一下。")
        post.return_value = completion(json.dumps({"cards": [fields]}))
        response = await self.client.post("/api/generate", json={"candidates": [candidate.model_dump()]})
        self.assertIn("loanword_origin", post.call_args.kwargs["json"]["messages"][0]["content"])
        card = response.json()[0]
        self.assertEqual(card["loanword_origin"], "relax")
        preview = (await self.client.post("/api/preview", json=card)).json()
        self.assertIn('<div style="font-size:26px; font-weight:700;">リラックスする</div>', preview["front"])
        self.assertIn('<div style="text-align:left; font-size:15px; line-height:1.6; color:#555;">[例] 家で<b>リラックスした</b>。</div>', preview["front"])
        self.assertNotIn("<rt>", preview["front"])
        self.assertNotIn("放松", preview["front"])
        self.assertNotIn("relax", preview["front"])
        self.assertNotIn("②", preview["front"])
        self.assertIn('<div style="font-size:26px; font-weight:700;">リラックスする</div>', preview["back"])
        self.assertIn('font-size:24px; font-weight:700; margin-bottom:8px;">relax<span', preview["back"])
        self.assertNotIn("<b>词源：</b>", preview["back"])
        self.assertIn("放松（源自英语 relax）", preview["back"])
        self.assertIn(fields["inflection"], preview["back"])
        exported = await self.client.post("/api/export", json={"cards": [card]})
        validate_template(exported.content, "ja")
        row = next(csv.reader(io.StringIO(exported.content.decode("utf-8-sig"))))
        self.assertEqual(row, [preview["front"], preview["back"]])
        package = await self.client.post("/api/export/apkg", json={"cards": [card]})
        with zipfile.ZipFile(io.BytesIO(package.content)) as archive, TemporaryDirectory() as folder:
            path = Path(folder) / "collection.anki2"
            path.write_bytes(archive.read("collection.anki2"))
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT flds FROM notes").fetchone()[0].split("\x1f"), row)
                model = next(iter(json.loads(db.execute("SELECT models FROM col").fetchone()[0]).values()))
                self.assertEqual(model["tmpls"][0]["afmt"], "{{Back}}")

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.deepseek.httpx.post")
    async def test_long_clause_and_adjectival_headword(self, post):
        source = ("私が楽な服を探していた日のことなんですけど、"
                  "今日はもっと**楽な**気持ちで聞いてください、"
                  "そして時間があったらご家族にもこの番組を紹介してください。")
        candidate = extract_candidates(source, "ja")[0]
        self.assertEqual(candidate.example, "今日はもっと楽な気持ちで聞いてください")
        self.assertIn("楽な服", candidate.context)
        fields = dict(JAPANESE_FIELDS, entry="楽な", entry_reading="楽[らく]な", part_of_speech="二类形容词",
                      focus="楽な", inflection="楽＋な", example_reading="今日[きょう]はもっと楽[らく]な気持[きも]ちで聞[き]いてください")
        post.return_value = completion(json.dumps({"cards": [fields]}))
        response = await self.client.post("/api/generate", json={"candidates": [candidate.model_dump()]})
        prompt = post.call_args.kwargs["json"]["messages"]
        self.assertEqual(json.loads(prompt[1]["content"])[0]["example"], candidate.example)
        card = response.json()[0]
        self.assertEqual((card["entry"], card["entry_reading"], card["focus"]), ("楽", "楽[らく]", "楽な"))
        self.assertEqual(card["example"], candidate.example)
        self.assertEqual(card["example_reading"], fields["example_reading"])

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.deepseek.httpx.post")
    async def test_saved_long_examples_are_shortened_unless_edited(self, post):
        full = "最初に番組を始めたときのお話をしたいんですが、誰もが気付かぬうちに季節が変わり、今年ももうすぐ終わりですね。"
        candidate = dict(id=1, term="気付かぬ", example=full, line=1, context=full, language="ja")
        post.return_value = completion(json.dumps({"cards": [JAPANESE_FIELDS]}))
        for keep, expected in [(False, "誰もが気付かぬうちに季節が変わり"), (True, full)]:
            candidate["preserve_example"] = keep
            response = await self.client.post("/api/generate", json={"candidates": [candidate]})
            self.assertEqual(response.json()[0]["example"], expected)
            sent = json.loads(post.call_args.kwargs["json"]["messages"][1]["content"])[0]
            self.assertNotIn("preserve_example", sent)
            self.assertEqual(sent["example"], expected)
            self.assertEqual(sent["context"], full)

    def test_adjective_rules_do_not_strip_lexical_kana(self):
        for original, expected in [("静かな", "静か"), ("便利だ", "便利"), ("一般的な", "一般的"),
                                   ("どんなに", "どんなに"), ("こんなに", "こんなに"), ("楽に", "楽"),
                                   ("大きな", "大きな"), ("さかな", "さかな"), ("ような", "ような")]:
            fields = JapaneseGeneratedFields(**dict(JAPANESE_FIELDS, entry=original, entry_reading=original))
            self.assertEqual((fields.entry, fields.entry_reading), (expected, expected))

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.deepseek.httpx.post")
    async def test_dictionary_pitch_uses_checked_headword_reading(self, post):
        candidate = extract_candidates("**過酷な**条件だ。", "ja")[0]
        fields = dict(JAPANESE_FIELDS, entry="過酷な", entry_reading="過酷[かこく]な", pitch="①",
                      part_of_speech="二类形容词", example_reading="過酷[かこく]な条件[じょうけん]だ。")
        post.return_value = completion(json.dumps({"cards": [fields]}))
        response = await self.client.post("/api/generate", json={"candidates": [candidate.model_dump()]})
        card, = response.json()
        self.assertEqual((card["entry"], card["pitch"]), ("過酷", "⓪"))
        card["pitch"] = "①"
        preview = (await self.client.post("/api/preview", json=card)).json()
        self.assertIn(">①</span>", preview["back"])
        self.assertEqual(preview["suggested_pitch"], "⓪")

    def test_pitch_ambiguity_and_accepted_variants(self):
        self.assertEqual(headword_accent("複数", "複数[ふくすう]", "⓪"), "③")
        self.assertEqual(headword_accent("美しい", "美[うつく]しい", "③"), "④")
        self.assertEqual(headword_accent("考える", "考[かんが]える", "④"), "④")
        self.assertEqual(headword_accent("はし", "はし", "未确认"), "未确认")
        self.assertEqual(headword_accent("橋", "橋[はし]", "①"), "②")
        self.assertEqual(headword_accent("一日", "一日[いちにち]", "⓪"), "⓪")
        self.assertEqual(headword_accent("行う", "別[べつ]", "③"), "③")

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.deepseek.httpx.post")
    async def test_separated_marks_share_one_card_and_keep_both_highlights(self, post):
        items = extract_candidates("**どんなに**過酷なものになる**かを**", "ja")
        term = " … ".join(item.term for item in items)
        candidate = dict(items[0].model_dump(), term=term, preserve_example=True)
        fields = dict(JAPANESE_FIELDS, entry="どんなに〜か", entry_reading="どんなに〜か",
                      focus="どんなに", example_reading="どんなに過酷[かこく]なものになるかを",
                      part_of_speech="间接疑问句型", meaning="程度疑问", inflection="", translation="会变得多么严酷")
        post.return_value = completion(json.dumps({"cards": [fields]}))
        response = await self.client.post("/api/generate", json={"candidates": [candidate]})
        card, = response.json()
        sent, = json.loads(post.call_args.kwargs["json"]["messages"][1]["content"])
        self.assertEqual(sent["marks"], ["どんなに", "かを"])
        self.assertEqual((card["focus"], card["pitch"]), (term, "未确认"))
        preview = (await self.client.post("/api/preview", json=card)).json()
        self.assertIn("<b>どんなに</b>過酷なものになる<b>かを</b>", preview["front"])
        self.assertIn("<b>どんなに</b><ruby>過<rt>か</rt></ruby><ruby>酷<rt>こく</rt></ruby>なものになる<b>かを</b>", preview["back"])
        exported = await self.client.post("/api/export", json={"cards": [card]})
        row = next(csv.reader(io.StringIO(exported.content.decode("utf-8-sig"))))
        self.assertEqual(row, [preview["front"], preview["back"]])

    def test_short_examples_and_marks_spanning_commas_stay_intact(self):
        self.assertEqual(extract_candidates("はい、**元気**です。", "ja")[0].example, "はい、元気です。")
        long_text = "説明" * 20 + "、私は**見て、聞いて**覚えました、" + "説明" * 20 + "。"
        self.assertIn("見て、聞いて", extract_candidates(long_text, "ja")[0].example)

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.deepseek.httpx.post")
    async def test_japanese_translation_generation_and_exact_template_export(self, post):
        with patch("anki_app.deepseek._post_markdown", return_value=completion("誰もが気付かぬうちに")) as translate:
            translated = await self.client.post("/api/translate", json={"text": "每个人都在不知不觉间", "language": "ja"})
        self.assertEqual(translated.status_code, 200)
        self.assertEqual(translated.json()["markdown"], "誰もが気付かぬうちに\n")
        self.assertIn("日文 Markdown", translate.call_args.kwargs["json"]["messages"][0]["content"])

        example = (PROJECT_DIR / "examples" / "japanese.md").read_text(encoding="utf-8")
        candidate = extract_candidates(example, "ja")[0]
        fields = {
            "id": 1,
            "entry": "リラックスする",
            "pitch": "②（中高型）",
            "entry_reading": "リラックスする",
            "part_of_speech": "サ变动词（第三类动词）；自动词",
            "meaning": "放松；放松身心。",
            "example_reading": "字幕[じまく]を見[み]ながらでも大丈夫[だいじょうぶ]なのでラジオのように楽[らく]な気[き]持[も]ちでコーヒー片手[かたて]にリラックスして聞[き]いていただけると嬉[うれ]しいです。",
            "focus": "リラックスして",
            "inflection": "「リラックスして」是て形，修饰「聞く」，表示放松地听。",
            "loanword_origin": "relax",
            "translation": "边看字幕也没关系。如果你能像听广播一样，一边喝咖啡一边放松地听，我会很高兴。",
        }
        post.return_value = completion(json.dumps({"cards": [fields]}, ensure_ascii=False))
        generated = await self.client.post("/api/generate", json={
            "candidates": [{**candidate.model_dump(), "preserve_example": True}],
        })
        self.assertEqual(generated.status_code, 200)
        card = generated.json()[0]
        self.assertEqual(card["language"], "ja")
        self.assertEqual(card["example"], candidate.example)
        preview = (await self.client.post("/api/preview", json=card)).json()
        exported = await self.client.post("/api/export", json={"cards": [card], "source_name": "日语材料"})
        self.assertEqual(exported.status_code, 200)
        validate_template(JAPANESE_TEMPLATE.read_bytes(), "ja")
        validate_template(exported.content, "ja")
        rows = list(csv.reader(io.StringIO(exported.content.decode("utf-8-sig"))))
        with JAPANESE_TEMPLATE.open(encoding="utf-8-sig", newline="") as file:
            expected = next(csv.reader(file))
        self.assertEqual(rows, [expected])
        self.assertEqual(rows[0], [preview["front"], preview["back"]])
        for side in rows[0]:
            self.assertIn("background-color:var(--ja-paper,#fbfbf7)", side)
            self.assertIn(".nightMode,.night_mode", side)
        self.assertIn('<div style="font-size:26px; font-weight:700;">リラックスする</div>', preview["front"])
        self.assertIn(f'[例] {candidate.example.replace("リラックスして", "<b>リラックスして</b>")}', preview["front"])
        self.assertIn("リラックスする</div>", preview["back"])
        self.assertIn("<ruby>字<rt>じ</rt></ruby><ruby>幕<rt>まく</rt></ruby>", preview["back"])
        self.assertIn(">②</span>", preview["back"])
        self.assertIn("<b>例句：</b>", preview["back"])
        self.assertNotIn("<b>例句</b>", preview["back"])
        self.assertNotIn("②", preview["front"])
        for text in ("读音", "原文例句", "东京式音调", "中高型"):
            self.assertNotIn(text, preview["back"])
        self.assertIn("anki-ja.csv", exported.headers["content-disposition"])

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.image_ocr.httpx.post")
    async def test_japanese_ocr(self, post):
        post.return_value = completion("今日はいい天気です。")
        result = await self.client.post("/api/image/extract", files={"image": ("page.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)}, data={"language": "ja"})
        self.assertEqual(result.status_code, 200)
        self.assertIn("今日はいい天気です。", result.json()["markdown"])
        prompt = post.call_args.kwargs["json"]["messages"][0]["content"]
        self.assertIn("日文正文", prompt)
        self.assertIn("汉字", prompt)

    async def test_japanese_video_prefers_japanese_subtitles(self):
        jobs = VideoJobs(PROJECT_DIR)
        self.addCleanup(jobs.shutdown)
        tools = Mock(spec=MediaTools)
        jobs.tools = tools
        japanese = Stream(2, "jpn", "Japanese", False)
        tools.probe.return_value = Video((Stream(1, "eng", "English", True), japanese), None, 5)
        tools.extract_subtitles.return_value = "1\n00:00:01,000 --> 00:00:02,000\n今日はいい天気です。\n"
        with patch("anki_app.main.video_jobs", jobs):
            response = await self.client.post("/api/video/jobs", files={"video": ("lesson.mp4", b"video")}, data={"language": "ja"})
            self.assertEqual(response.status_code, 202)
            url = "/api/video/jobs/" + response.json()["id"]
            async with asyncio.timeout(5):
                while True:
                    state = (await self.client.get(url)).json()
                    if state["state"] in {"ready", "failed"}:
                        break
                    await asyncio.sleep(.03)
            self.assertEqual(state["state"], "ready")
            self.assertEqual(state["language"], "ja")
            self.assertEqual(tools.extract_subtitles.call_args.args[1], japanese)
            self.assertIn("今日はいい天気です。", state["documents"]["reading"])


class JapaneseRenderingTests(unittest.TestCase):
    def test_focus_boundary_inside_compound_preserves_both_readings(self):
        card = Card(language="ja", entry="校", entry_reading="校[こう]", focus="校",
                    example="今日、学校へ。", example_reading="今日[きょう]、学校[がっこう]へ。")
        front, back = render_card(card)
        self.assertNotIn("<rt>", front)
        self.assertIn("<ruby>今日<rt>きょう</rt></ruby>、<ruby>学<rt>がっ</rt></ruby><b><ruby>校<rt>こう</rt></ruby></b>", back)
        self.assertEqual(card.example_reading, "今日[きょう]、学校[がっこう]へ。")

    def test_ruby_and_highlight_escape_editable_content(self):
        card = Card(language="ja", entry="言葉", entry_reading="言葉[ことば]", example="言葉を忘れた。", example_reading="言葉[ことば]を忘[わす]れた。", focus="言葉", meaning="<script>")
        front, back = render_card(card)
        self.assertIn("<b>言葉</b>を忘れた。", front)
        self.assertNotIn("<ruby>", front)
        self.assertNotIn("ことば", front)
        ruby = "<ruby>言<rt>こと</rt></ruby><ruby>葉<rt>ば</rt></ruby>"
        self.assertIn('font-size:26px; font-weight:700;">' + ruby + "</div>", back)
        self.assertNotIn('font-size:24px; font-weight:700; margin-bottom:8px;">', back)
        self.assertIn("<b>" + ruby + "</b>", back)
        self.assertIn("&lt;script&gt;", back)
        card.example = "言葉を覚えた。"
        _, edited = render_card(card)
        self.assertIn("<b>言葉</b>を覚えた。", edited)

    def test_example_front_strips_inline_kana_hints_and_escapes_html(self):
        card = Card(language="ja", entry="読[よ]む", example="本[ほん]を読[よ]む。<script>", focus="読む")
        front, _ = render_card(card, entry_audio="word.mp3", example_audio="sentence.mp3")
        self.assertIn('<div style="font-size:26px; font-weight:700;">読む</div>', front)
        self.assertIn('<div style="text-align:left; font-size:15px; line-height:1.6; color:#555;">[例] 本を<b>読む</b>。&lt;script&gt;</div>', front)
        for value in ("[ほん]", "[よ]", "<rt>", "[sound:"):
            self.assertNotIn(value, front)

    def test_katakana_loanword_replaces_headword_row_only_without_kanji(self):
        katakana = Card(language="ja", entry="ホーム", entry_reading="ホーム", pitch="①",
                        loanword_origin="英语 platform", meaning="站台，月台（「プラットホーム」的缩略）",
                        example="列車がホームに進入する", example_reading="列車[れっしゃ]がホームに進入[しんにゅう]する", focus="ホーム")
        front, back = render_card(katakana)
        self.assertIn("[例] 列車が<b>ホーム</b>に進入する", front)
        self.assertIn('<div style="font-size:26px; font-weight:700;">ホーム</div>', back)
        self.assertIn('font-size:24px; font-weight:700; margin-bottom:8px;">platform<span style="font-size:0.68em; margin-left:0.4em;">①</span></div>', back)
        self.assertNotIn("<b>词源：</b>", back)
        self.assertNotIn(">英语 ", back)
        self.assertIn('<div style="margin-bottom:8px;"><b>例句：</b>', back)

        mixed = Card(language="ja", entry="メール送信", entry_reading="メール送信[そうしん]", pitch="③",
                     loanword_origin="mail", meaning="发送邮件（メール来自英语 mail）",
                     example="メール送信が完了した。", example_reading="メール送信[そうしん]が完了[かんりょう]した。", focus="メール送信")
        _, mixed_back = render_card(mixed)
        self.assertIn('font-size:26px; font-weight:700;">メール<ruby>送信<rt>そうしん</rt></ruby><span', mixed_back)
        self.assertNotIn('font-size:24px; font-weight:700; margin-bottom:8px;">', mixed_back)
        self.assertNotIn("<b>词源：</b>", mixed_back)

    def test_answer_accent_uses_numbers_and_omits_uncertain_values(self):
        for pitch, number in (
            ("⓪（平板型）", "⓪"), ("3", "③"), ("東京式音調：②", "②"),
            ("东京式音调：②（中高型）", "②"), ("未确认", ""), ("随前项变化", ""),
            ("①（「よう」）", ""),
        ):
            with self.subTest(pitch=pitch):
                _, back = render_card(Card(language="ja", entry="～のように", pitch=pitch))
                if number:
                    self.assertIn(f">{number}</span>", back)
                else:
                    self.assertNotIn("<span", back)

    def test_japanese_bilibili_captions_and_overlap(self):
        srt = "1\n00:00:01,000 --> 00:00:02,000\nこんにちは。\n"
        with TemporaryDirectory() as directory:
            video = BilibiliVideo(Mock(), {"subtitles": {"en": [{"ext": "srt", "data": ""}], "ja-JP": [{"ext": "srt", "data": srt}]}}, _ExtractorLog(), Path(directory))
            self.assertEqual(video.subtitles_for("ja"), [Cue(1000, 2000, "こんにちは。")])
        self.assertEqual(merge_overlap("今日はいい天気です", "いい天気です。散歩に行きます。", "ja"), "。散歩に行きます。")

    def test_existing_subtitle_database_defaults_to_english(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "subtitles.sqlite3"
            with closing(sqlite3.connect(path)) as connection, connection:
                connection.execute("CREATE TABLE subtitles (id TEXT PRIMARY KEY, title TEXT, source TEXT, url TEXT, saved_at TEXT, reading TEXT, original_reading TEXT, subtitles TEXT)")
                connection.execute("INSERT INTO subtitles VALUES ('old', 'Old', 'subtitles', NULL, '2026', 'old', 'old', 'old')")
            library = SubtitleLibrary(path)
            self.assertEqual(library.get("old")["language"], "en")
            library.save("new", "日文", lambda _: {"title": "New", "language": "ja", "source": "subtitles", "url": None, "documents": {"reading": "日文", "subtitles": "日文"}})
            self.assertEqual(library.get("new")["language"], "ja")


if __name__ == "__main__":
    unittest.main()
