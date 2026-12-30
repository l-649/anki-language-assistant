import asyncio
import os
import unittest
from unittest.mock import patch

import httpx
from fastapi import HTTPException, Request

from anki_app.deepseek import TRANSLATION_TEXT_LIMIT
from anki_app.main import TranslationRequest, app, process_text


def completion(content, finish_reason="stop"):
    return httpx.Response(
        200,
        request=httpx.Request("POST", "https://api.deepseek.com/chat/completions"),
        json={"choices": [{"message": {"content": content}, "finish_reason": finish_reason}]},
    )


class TranslationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")
        self.addAsyncCleanup(self.client.aclose)

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.deepseek._post_markdown")
    async def test_organize_retains_original_language_and_marks(self, post):
        page = await self.client.get("/translate?mode=organize", headers={"cookie": "anki-language=ja"})
        self.assertIn("整理为阅读文档", page.text)
        self.assertNotIn("直接阅读", page.text)
        self.assertNotIn('id="translate-ai"', page.text)
        self.assertIn('id="translate-furigana-btn"', page.text)
        payload = {"text": "散歩 今日は**晴れ**です", "mode": "organize", "language": "ja"}
        post.return_value = completion("# 散歩\n\n今日は**晴れ**です。")
        result = await self.client.post("/api/translate", json=payload)
        self.assertEqual(result.json()["markdown"], "# 散歩\n\n今日は**晴れ**です。\n")
        self.assertIn("不要翻译", post.call_args.kwargs["json"]["messages"][0]["content"])
        for changed in ["今天是晴天", "散歩 今日は晴れです", "散歩 今日は**晴れ**でした"]:
            post.return_value = completion(changed)
            self.assertEqual((await self.client.post("/api/translate", json=payload)).status_code, 502)

    async def test_translation_page_and_navigation(self):
        page = await self.client.get("/translate")
        self.assertEqual(page.status_code, 200)
        self.assertIn('id="translate-text"', page.text)
        self.assertIn('id="translate-send-to-anki"', page.text)
        self.assertIn('/static/reading_editor.js', page.text)
        self.assertIn('/static/translation.js', page.text)
        self.assertIn('data-anki-feedback="translate-anki-feedback"', page.text)
        self.assertIn('href="http://localhost/anki#candidate-title">查看清单', page.text)
        anki = await self.client.get("/anki")
        self.assertIn('href="http://localhost/translate"', anki.text)

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only", "DEEPSEEK_MODEL": "deepseek-flash"})
    @patch("anki_app.deepseek._post_markdown")
    async def test_translation_can_be_extracted_into_anki_candidates(self, post):
        original = "# 雨天\n\n下雨提醒我放慢脚步。"
        post.return_value = completion("```markdown\n# Rainy day\r\n\r\nRain reminds me to slow down.\n```")
        response = await self.client.post("/api/translate", json={"title": "Rainy day.md", "text": original})
        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertEqual(result, {"title": "Rainy day", "markdown": "# Rainy day\n\nRain reminds me to slow down.\n"})
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["model"], "deepseek-flash")
        self.assertEqual(payload["messages"][1], {"role": "user", "content": original})
        self.assertNotIn("response_format", payload)

        marked = result["markdown"].replace("slow down", "**slow down**")
        extracted = await self.client.post("/api/extract", files={"markdown": ("Rainy day.md", marked)})
        self.assertEqual(extracted.status_code, 200)
        candidates = extracted.json()["candidates"]
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["term"], "slow down")
        self.assertEqual(candidates[0]["example"], "Rain reminds me to slow down.")

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-only"})
    @patch("anki_app.deepseek._post_markdown")
    async def test_rejects_empty_input_and_incomplete_translation(self, post):
        empty = await self.client.post("/api/translate", json={"text": " \n "})
        self.assertEqual(empty.status_code, 400)
        too_long = await self.client.post("/api/translate", json={"text": "中" * (TRANSLATION_TEXT_LIMIT + 1)})
        self.assertEqual(too_long.status_code, 422)
        post.assert_not_called()

        for content, reason in [("Partial", "length"), ("  ", "stop")]:
            with self.subTest(reason=reason, content=content):
                post.return_value = completion(content, reason)
                response = await self.client.post("/api/translate", json={"text": "你好"})
                self.assertEqual(response.status_code, 502)
                self.assertIn("完整译文", response.json()["detail"])

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": ""})
    async def test_reports_missing_deepseek_key(self):
        page = await self.client.get("/translate?mode=organize")
        self.assertIn("整理为阅读文档", page.text)
        form = page.text.split('id="translate-form"', 1)[1].split("</form>", 1)[0]
        self.assertIn("DEEPSEEK_API_KEY", form)
        response = await self.client.post("/api/translate", json={"text": "你好"})
        self.assertEqual(response.status_code, 503)
        self.assertIn("DEEPSEEK_API_KEY", response.json()["detail"])

    @patch.dict("anki_app.main.TEXT_TIMEOUTS", short=0.05)
    async def test_timeout_stops_pending_organize(self):
        stopped = asyncio.Event()

        async def slow(*args):
            try:
                await asyncio.sleep(5)
            finally:
                stopped.set()

        with patch("anki_app.main.organize_reading", slow):
            response = await self.client.post("/api/translate", json={"mode": "organize", "text": "晴れ"})
        self.assertEqual(response.status_code, 504)
        self.assertEqual(response.json()["detail"], "DeepSeek 整理超时，请稍后重试。")
        self.assertTrue(stopped.is_set())

    async def test_disconnect_cancels_upstream_translation(self):
        pending = asyncio.get_running_loop().create_future()

        async def translate(*args):
            return await pending

        async def disconnect():
            return {"type": "http.disconnect"}

        request = Request({"type": "http"}, receive=disconnect)
        with patch("anki_app.main.translate_to_language", translate), self.assertRaises(HTTPException) as error:
            await process_text(TranslationRequest(text="你好"), request)
        self.assertEqual(error.exception.status_code, 499)
        self.assertTrue(pending.cancelled())


if __name__ == "__main__":
    unittest.main()
