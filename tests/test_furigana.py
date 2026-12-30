import unittest

import httpx

from anki_app.furigana import annotate_blocks, annotate_text, checked_reading, display_runs, katakana_to_hiragana, ruby_parts
from anki_app.main import app


class FuriganaUnitTests(unittest.TestCase):
    def test_display_uses_unique_character_alignment_without_changing_the_reading(self):
        for word, reading, expected in [
            ("学校", "がっこう", ["がっ", "こう"]),
            ("勉強", "べんきょう", ["べん", "きょう"]),
            ("電話", "でんわ", ["でん", "わ"]),
            ("時間", "じかん", ["じ", "かん"]),
            ("日本語", "にほんご", ["に", "ほん", "ご"]),
            ("発表", "はっぴょう", ["はっ", "ぴょう"]),
            ("手紙", "てがみ", ["て", "がみ"]),
            ("図書館", "としょかん", ["と", "しょ", "かん"]),
            ("人々", "ひとびと", ["ひと", "びと"]),
            ("電話", "デンワ", ["デン", "ワ"]),
        ]:
            with self.subTest(word=word):
                self.assertEqual(display_runs([(word, reading)]), list(zip(word, expected)))

    def test_unresolved_or_irregular_readings_stay_together(self):
        pairs = [
            ("今日", "きょう"), ("大人", "おとな"), ("明日", "あした"),
            ("一昨日", "おととい"), ("一人", "ひとり"), ("学校", "がこう"),
            ("4月", "しがつ"), ("学校", ""), ("勉強", "べんきょ"),
        ]
        self.assertEqual(display_runs(pairs), pairs)

    def test_corpus_and_cards_agree_on_dates_counters_and_context(self):
        for text, spoken in [
            ("四月一日、七月七日、九月二十四日。", "しがつついたち、しちがつなのか、くがつにじゅうよっか。"),
            ("4月1日、７月４日、9月20日。", "しがつついたち、しちがつよっか、くがつはつか。"),
            ("一日中、二人、四人、二十歳。", "いちにちじゅう、ふたり、よにん、はたち。"),
            ("一本、三本、六匹、八杯。", "いっぽん、さんぼん、ろっぴき、はっぱい。"),
            ("一冊、六個、三階、八回。", "いっさつ、ろっこ、さんがい、はっかい。"),
            ("誕生日、中国人、外国人。", "たんじょうび、ちゅうごくじん、がいこくじん。"),
            ("4時、7時、9時、10分間、2日間。", "よじ、しちじ、くじ、じゅっぷんかん、ふつかかん。"),
            ("十分な時間。十分後。", "じゅうぶんなじかん。じゅっぷんご。"),
            ("私は日本語で何を話す？", "わたしはにほんごでなにをはなす？"),
            ("学校へ行った。会議を行った。", "がっこうへいった。かいぎをおこなった。"),
        ]:
            with self.subTest(text=text):
                for runs in [annotate_text(text), ruby_parts(checked_reading(text, ""))]:
                    self.assertEqual("".join(base for base, _ in runs), text)
                    self.assertEqual("".join(rt or base for base, rt in runs), spoken)

    def test_model_hints_must_align_and_are_checked_against_dictionary(self):
        self.assertEqual(checked_reading("食べた。", "食[たべ]べた。"), "食[た]べた。")
        self.assertEqual(checked_reading("学校へ行く。", "学校[がこう]へ行[おこな]く。"), "学校[がっこう]へ行[い]く。")
        self.assertEqual(checked_reading("明日は雨。", "明日[あした]は雨[あめ]。"), "明日[あした]は雨[あめ]。")
        self.assertEqual(checked_reading("一日", "一日[ついたち]"), "一日[ついたち]")
        self.assertEqual(checked_reading("人気のない道", "人気[ひとけ]のない道[みち]"), "人気[ひとけ]のない道[みち]")
        self.assertEqual(checked_reading("学校へ。", "校[こう]へ！"), "学校[がっこう]へ。")
        self.assertEqual(checked_reading("かな", "漢字[かんじ]"), "かな")
        self.assertEqual("".join(rt or b for b, rt in ruby_parts("2026年[ねん]4月[がつ]")), "2026ねん4がつ")

    def test_katakana_to_hiragana_preserves_non_katakana(self):
        self.assertEqual(katakana_to_hiragana("ガッコウ123ABCー・"), "がっこう123ABCー・")

    def test_annotate_text_aligns_okurigana_and_preserves_exact_text(self):
        samples = [
            "ゆみやで学校へ。のびくん、書類はまだかね？",
            "誰もが気付かぬうちに、今日は一人で大人になった。",
            "お買い上げありがとうございます。取り出した。",
            "  先頭スペース\n改行付き 行き交う人々  ",
            "ひらがなとカタカナとEnglish only!",
        ]
        for text in samples:
            with self.subTest(text=text):
                pairs = annotate_text(text)
                self.assertEqual("".join(base for base, _ in pairs), text)

        annotated = dict(annotate_text("誰もが気付かぬうちに、今日は一人で大人になった。"))
        self.assertEqual(annotated.get("誰"), "だれ")
        self.assertEqual(annotated.get("気"), "き")
        self.assertEqual(annotated.get("付"), "づ")
        self.assertEqual(annotated.get("今日"), "きょう")
        self.assertEqual(annotated.get("一人"), "ひとり")
        self.assertEqual(annotated.get("大人"), "おとな")

        okurigana = annotate_text("お買い上げ")
        self.assertEqual(okurigana, [["お", ""], ["買", "か"], ["い", ""], ["上", "あ"], ["げ", ""]])

        no_kanji = annotate_text("ひらがなとカタカナとEnglish")
        self.assertEqual(no_kanji, [["ひらがなとカタカナとEnglish", ""]])

    def test_annotate_blocks_handles_empty_entries(self):
        result = annotate_blocks(["", "学校"])
        self.assertEqual(result, [[], [["学", "がっ"], ["校", "こう"]]])


class FuriganaApiAndTemplateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")
        self.addAsyncCleanup(self.client.aclose)

    async def test_furigana_api_returns_annotated_blocks_and_enforces_limit(self):
        response = await self.client.post("/api/furigana", json={"blocks": ["学校へ行く。", "今日は晴れ。"]})
        self.assertEqual(response.status_code, 200, response.text)
        blocks = response.json()["blocks"]
        self.assertEqual(len(blocks), 2)
        self.assertEqual("".join(base for base, _ in blocks[0]), "学校へ行く。")
        self.assertEqual(blocks[0][:2], [["学", "がっ"], ["校", "こう"]])
        self.assertIn(["行", "い"], blocks[0])
        self.assertIn(["今日", "きょう"], blocks[1])

        too_large = await self.client.post("/api/furigana", json={"blocks": ["漢" * 200_001]})
        self.assertEqual(too_large.status_code, 413)

    async def test_furigana_toggle_renders_only_in_japanese_mode(self):
        for path, button_id in (
            ("/video", "furigana-toggle-btn"),
            ("/translate", "translate-furigana-btn"),
            ("/image", "image-furigana-btn"),
        ):
            ja_page = await self.client.get(path, headers={"Cookie": "anki-language=ja"})
            self.assertEqual(ja_page.status_code, 200)
            self.assertIn(button_id, ja_page.text)
            self.assertIn("假名注音", ja_page.text)

            en_page = await self.client.get(path, headers={"Cookie": "anki-language=en"})
            self.assertEqual(en_page.status_code, 200)
            self.assertNotIn(button_id, en_page.text)


if __name__ == "__main__":
    unittest.main()
