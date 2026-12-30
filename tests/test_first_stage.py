import csv
import io
import json
import os
import unittest
from unittest.mock import patch

import httpx

from anki_app.anki_csv import validate_template
from anki_app.main import DEFAULT_TEMPLATE, app
from anki_app.markdown_source import extract_candidates


class FirstStageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")
        self.addAsyncCleanup(self.client.aclose)

    async def test_extraction_and_uploaded_project_template(self):
        result = await self.client.post("/api/extract", files={
            "markdown": ("source.md", b"I enjoy the rain.It's a good **reminder** to slow down."),
            "template": (DEFAULT_TEMPLATE.name, DEFAULT_TEMPLATE.read_bytes()),
        })
        self.assertEqual(result.status_code, 200)
        candidates = result.json()["candidates"]
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["term"], "reminder")
        self.assertEqual(candidates[0]["example"], "It's a good reminder to slow down.")

    def test_markdown_syntax_and_repeated_occurrences(self):
        source = (
            "A **multiline\nphrase** occurs here.\n\n"
            "A **multiline phrase** occurs here.\n\n"
            "A __multiline phrase__ occurs somewhere else.\n\n"
            "Here is a `**literal**` and some \\*\\*escaped\\*\\* text.\n\n"
            "~~~text\n**ignored**\n~~~\n"
        )
        candidates = extract_candidates(source)
        self.assertEqual([item.term for item in candidates], ["multiline phrase"] * 2)
        self.assertEqual(candidates[0].line, 1)
        self.assertNotEqual(candidates[0].example, candidates[1].example)

    def test_adjacent_marks_preserve_each_boundary_and_the_original_example(self):
        candidates = extract_candidates("その**手紙****読ま****ない**理由。\n\n**\\*\\*\\*\\*印**。", "ja")
        self.assertEqual([item.term for item in candidates], ["手紙", "読ま", "ない", "****印"])
        self.assertEqual([item.example for item in candidates[:3]], ["その手紙読まない理由。"] * 3)

    async def test_candidate_picker_can_review_a_document_over_the_bulk_import_limit(self):
        source = "\n\n".join(f"A **word{index}**." for index in range(301))
        files = {"markdown": ("long.md", source.encode())}
        bulk = await self.client.post("/api/extract", files=files)
        self.assertEqual(bulk.status_code, 400)
        picker = await self.client.post("/api/extract", files=files, data={"choose_candidates": "true"})
        self.assertEqual(picker.status_code, 200)
        self.assertEqual(len(picker.json()["candidates"]), 301)

    async def test_template_upload_rejects_incompatible_layout(self):
        result = await self.client.post("/api/extract", files={
            "markdown": ("source.md", b"A **word**."),
            "template": ("two-fields.csv", b"front,back\r\n"),
        })
        self.assertEqual(result.status_code, 400)
        self.assertIn("两列 HTML", result.json()["detail"])

    async def test_export_matches_preview_and_template(self):
        card = {
            "entry": "date",
            "ipa": "/deɪt/",
            "part_of_speech": "名词",
            "meaning": "枣 & 果实 <script>",
            "example": 'She said, "Add the dates."',
            "focus": "dates",
            "translation": "她说，把枣放进去。",
        }
        preview = (await self.client.post("/api/preview", json=card)).json()
        response = await self.client.post("/api/export", json={"cards": [card, card], "source_name": "英语.md"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["X-Duplicate-Cards"], "1")
        self.assertTrue(response.content.startswith(b"\xef\xbb\xbf"))
        validate_template(response.content)
        rows = list(csv.reader(io.StringIO(response.content.decode("utf-8-sig"))))
        self.assertEqual(rows, [[preview["front"], preview["back"]]])
        self.assertIn("<b>dates</b>", rows[0][1])
        self.assertIn("&amp;", rows[0][1])
        self.assertNotIn("<script>", rows[0][1])

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.deepseek.httpx.post")
    async def test_model_result_preserves_original_example(self, post):
        result = {"cards": [{
            "id": 1, "entry": "date", "ipa": "/deɪt/", "part_of_speech": "名词",
            "meaning": "枣", "translation": "我加了些枣。",
        }]}
        post.return_value = httpx.Response(
            200,
            request=httpx.Request("POST", "https://api.deepseek.com/chat/completions"),
            json={"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(result)}}]},
        )
        candidate = extract_candidates("I added some **dates**.")[0]
        response = await self.client.post("/api/generate", json={"candidates": [candidate.model_dump()]})
        self.assertEqual(response.status_code, 200)
        card = response.json()[0]
        self.assertEqual(card["example"], "I added some dates.")
        self.assertEqual(card["focus"], "dates")
        self.assertEqual(card["entry"], "date")

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.deepseek.httpx.post")
    async def test_contextual_focus_and_english_inflection_are_preserved_in_export(self, post):
        result = {"cards": [{
            "id": 1, "entry": "pick up", "focus": "picked them up", "ipa": "/pɪk ʌp/",
            "part_of_speech": "短语动词", "meaning": "捡起",
            "inflection": "pick → picked（加 -ed 构成一般过去式）", "translation": "她把它们捡了起来。",
        }]}
        post.return_value = httpx.Response(
            200,
            request=httpx.Request("POST", "https://api.deepseek.com/chat/completions"),
            json={"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(result)}}]},
        )
        candidate = extract_candidates("She **picked** them up.")[0]
        response = await self.client.post("/api/generate", json={"candidates": [candidate.model_dump()]})
        self.assertEqual(response.status_code, 200)
        card = response.json()[0]
        self.assertEqual((card["entry"], card["focus"], card["example"]), ("pick up", "picked them up", candidate.example))
        exported = await self.client.post("/api/export", json={"cards": [card]})
        self.assertEqual(exported.status_code, 200)
        validate_template(exported.content)
        back = next(csv.reader(io.StringIO(exported.content.decode("utf-8-sig"))))[1]
        self.assertIn("<b>picked them up</b>", back)
        self.assertIn(card["inflection"], back)

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.deepseek.httpx.post", side_effect=ImportError("missing socksio"))
    async def test_generation_reports_missing_proxy_dependency(self, post):
        candidate = extract_candidates("I added some **dates**.")[0]
        response = await self.client.post("/api/generate", json={"candidates": [candidate.model_dump()]})
        self.assertEqual(response.status_code, 502)
        self.assertIn("SOCKS 代理", response.json()["detail"])


if __name__ == "__main__":
    unittest.main()
