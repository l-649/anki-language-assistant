import base64
import unittest
from unittest.mock import Mock, patch

import httpx

from anki_app.image_ocr import (
    IMAGE_FILE_LIMIT,
    ImageOCRError,
    clean_extracted_markdown,
    detect_image_mime,
    extract_image_english,
    render_image_markdown,
)
from anki_app.main import app


SAMPLE_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
SAMPLE_JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 32
SAMPLE_WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 16
SAMPLE_GIF = b"GIF89a" + b"\x00" * 32


class ImageOCRUnitTests(unittest.TestCase):
    def test_detect_image_mime_recognizes_supported_formats(self):
        self.assertEqual(detect_image_mime(SAMPLE_PNG), "image/png")
        self.assertEqual(detect_image_mime(SAMPLE_JPEG), "image/jpeg")
        self.assertEqual(detect_image_mime(SAMPLE_WEBP), "image/webp")
        self.assertEqual(detect_image_mime(SAMPLE_GIF), "image/gif")
        with self.assertRaises(ImageOCRError) as ctx:
            detect_image_mime(b"%PDF-1.4 not an image")
        self.assertEqual(ctx.exception.status_code, 400)

    def test_clean_and_render_image_markdown(self):
        fenced = "```markdown\nHello world.\r\n\r\n\r\nSecond paragraph.   \n```"
        self.assertEqual(clean_extracted_markdown(fenced), "Hello world.\n\nSecond paragraph.")
        self.assertEqual(
            render_image_markdown("Lesson 01.png", fenced),
            "# Lesson 01\n\nHello world.\n\nSecond paragraph.\n",
        )

    def test_extract_image_english_builds_multimodal_payload(self):
        fake_response = Mock()
        fake_response.raise_for_status = Mock()
        fake_response.json.return_value = {
            "choices": [
                {
                    "message": {
                        "content": "```markdown\nThe quick brown fox jumps over the lazy dog.\n```",
                    }
                }
            ]
        }

        with (
            patch.dict("os.environ", {"DEEPSEEK_API_KEY": "sk-test", "DEEPSEEK_VISION_MODEL": "deepseek-flash"}, clear=False),
            patch("anki_app.image_ocr.httpx.post", return_value=fake_response) as mock_post,
        ):
            text = extract_image_english(SAMPLE_PNG, english_only=True)

        self.assertEqual(text, "The quick brown fox jumps over the lazy dog.")
        mock_post.assert_called_once()
        _, kwargs = mock_post.call_args
        payload = kwargs["json"]
        self.assertEqual(payload["model"], "deepseek-flash")
        self.assertEqual(payload["thinking"], {"type": "disabled"})
        user_content = payload["messages"][1]["content"]
        expected_b64 = base64.b64encode(SAMPLE_PNG).decode("ascii")
        self.assertEqual(user_content[1]["type"], "image_url")
        self.assertEqual(user_content[1]["image_url"]["url"], f"data:image/png;base64,{expected_b64}")

    def test_extract_image_english_reports_missing_key_and_http_errors(self):
        with patch.dict("os.environ", {"DEEPSEEK_API_KEY": ""}, clear=False):
            with self.assertRaises(ImageOCRError) as ctx:
                extract_image_english(SAMPLE_PNG)
            self.assertEqual(ctx.exception.status_code, 503)

        err_response = httpx.Response(401, request=httpx.Request("POST", "https://api.deepseek.com/chat/completions"))
        with (
            patch.dict("os.environ", {"DEEPSEEK_API_KEY": "sk-bad"}, clear=False),
            patch("anki_app.image_ocr.httpx.post", side_effect=httpx.HTTPStatusError("401", request=err_response.request, response=err_response)),
        ):
            with self.assertRaises(ImageOCRError) as ctx:
                extract_image_english(SAMPLE_PNG)
            self.assertIn("DEEPSEEK_API_KEY", str(ctx.exception))


class ImageRouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")
        self.addAsyncCleanup(self.client.aclose)

    async def test_image_page_and_navigation_render_cleanly(self):
        page = await self.client.get("/image")
        self.assertEqual(page.status_code, 200)
        self.assertIn('<h1 class="sr-only">图片识别</h1>', page.text)
        self.assertIn("/static/image.js", page.text)

        asset = await self.client.get("/static/image.js")
        self.assertEqual(asset.status_code, 200)
        self.assertGreater(len(asset.content), 200)

    async def test_image_extract_api_validation_and_success(self):
        empty = await self.client.post("/api/image/extract", files={"image": ("empty.png", b"", "image/png")})
        self.assertEqual(empty.status_code, 400)

        bad_type = await self.client.post(
            "/api/image/extract",
            files={"image": ("fake.png", b"not actually a png", "image/png")},
        )
        self.assertEqual(bad_type.status_code, 400)
        self.assertIn("PNG", bad_type.json()["detail"])

        too_big = await self.client.post(
            "/api/image/extract",
            files={"image": ("huge.png", SAMPLE_PNG + b"\x00" * IMAGE_FILE_LIMIT, "image/png")},
        )
        self.assertEqual(too_big.status_code, 413)

        with patch("anki_app.main.extract_image_english", return_value="First paragraph.\n\nSecond paragraph.") as mock_ocr:
            ok = await self.client.post(
                "/api/image/extract",
                files={"image": ("article-page1.png", SAMPLE_PNG, "image/png")},
                data={"english_only": "true"},
            )
        self.assertEqual(ok.status_code, 200)
        mock_ocr.assert_called_once_with(SAMPLE_PNG, english_only=True, language="en")
        body = ok.json()
        self.assertEqual(body["title"], "article-page1")
        self.assertEqual(body["text"], "First paragraph.\n\nSecond paragraph.")
        self.assertEqual(body["markdown"], "# article-page1\n\nFirst paragraph.\n\nSecond paragraph.\n")
        self.assertFalse(body["empty"])


if __name__ == "__main__":
    unittest.main()
