import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

from anki_app.main import APP_NAME, PROJECT_DIR, app
from anki_app.utils import content_disposition, safe_stem, sanitize_filename
from anki_app.video_jobs import VideoJobs
from anki_app.video_media import MediaTools


class CleanupAndIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")
        self.addAsyncCleanup(self.client.aclose)

    def test_filename_helpers(self):
        self.assertEqual(sanitize_filename('a<b>c:d/e\\f|g?h*i', default="fallback"), "a_b_c_d_e_f_g_h_i")
        self.assertEqual(sanitize_filename("   ...  ", default="fallback"), "fallback")
        self.assertEqual(safe_stem(r"C:\folder\Leah-raining day.md", default="anki"), "Leah-raining day")
        header = content_disposition("中文-anki.csv", fallback="anki.csv")
        self.assertIn('filename="anki.csv"', header)
        self.assertIn("filename*=UTF-8''", header)

    async def test_pages_and_static_assets_render_cleanly(self):
        for route, title in [
            ("/", "视频字幕"), ("/video", "视频字幕"), ("/video?saved=example", "语料文档"),
            ("/anki", "Anki 制卡"), ("/image", "图片识别"), ("/translate", "翻译与整理"),
            ("/video/library", "日语语料库"),
        ]:
            with self.subTest(route=route):
                response = await self.client.get(route, headers={"Cookie": "anki-language=ja"})
                self.assertEqual(response.status_code, 200)
                self.assertIn(APP_NAME, response.text)
                self.assertIn(f'<h1 class="sr-only">{title}</h1>', response.text)
                self.assertNotIn('class="brand', response.text)
                self.assertNotIn("整理为可标词的学习材料", response.text)
                self.assertNotIn("制作和导出记忆卡片", response.text)
                self.assertRegex(response.text, r"/static/app\.css\?v=\d+")
                self.assertRegex(response.text, r"/static/common\.js\?v=\d+")

        home = await self.client.get("/")
        self.assertIn("Anki 制卡", home.text)
        self.assertIn("/static/video.js", home.text)
        self.assertIn('data-anki-feedback="video-anki-feedback"', home.text)
        self.assertIn('href="http://localhost/anki#candidate-title">查看清单', home.text)

        anki = await self.client.get("/anki")
        self.assertIn('id="paste-mark-bold"', anki.text)
        self.assertIn('id="export-count"', anki.text)
        self.assertIn("/static/app.js", anki.text)
        self.assertNotIn("Markdown", anki.text)

        for asset in ("/static/app.css", "/static/common.js", "/static/app.js", "/static/video.js"):
            response = await self.client.get(asset)
            self.assertEqual(response.status_code, 200)
            self.assertGreater(len(response.content), 100)

    async def test_empty_video_upload_returns_400(self):
        tools = Mock(spec=MediaTools)
        jobs = VideoJobs(PROJECT_DIR)
        jobs.tools = tools
        self.addCleanup(jobs.shutdown)
        with patch("anki_app.main.video_jobs", jobs):
            response = await self.client.post("/api/video/jobs", files={"video": ("empty.mp4", b"")})
        self.assertEqual(response.status_code, 400)
        self.assertIn("非空视频文件", response.json()["detail"])

    async def test_shared_reader_loads_once_on_editable_pages_only(self):
        for path, prefix in [
            ("/video", "video"), ("/video?saved=example", "video"),
            ("/anki", "import"), ("/translate", "translate"), ("/image", "image"),
        ]:
            with self.subTest(path=path):
                page = await self.client.get(path, headers={"Cookie": "anki-language=ja"})
                self.assertEqual(page.status_code, 200)
                for script in ("reading_interactions.js", "reading_editor.js"):
                    self.assertEqual(page.text.count("/static/" + script), 1)
                for element in ("reading-canvas", "editor", "mark-bold-btn", "mode-source", "mode-rich"):
                    self.assertEqual(page.text.count(f'id="{prefix}-{element}"'), 1)
                self.assertEqual('id="video-versions"' in page.text, prefix == "video")
        library = await self.client.get("/video/library")
        self.assertNotIn("/static/reading_editor.js", library.text)
        self.assertNotIn("/static/reading_interactions.js", library.text)

    def test_video_jobs_shutdown_cleans_temporary_folders(self):
        jobs = VideoJobs(PROJECT_DIR)
        tools = Mock(spec=MediaTools)
        job = jobs._new_job("sample", tools)
        folder = Path(job.folder.name)
        self.assertTrue(folder.is_dir())
        jobs._jobs[job.id] = job
        jobs.shutdown()
        self.assertEqual(jobs._jobs, {})
        self.assertFalse(folder.exists())

    def test_env_example_exists_at_project_root(self):
        env_example = PROJECT_DIR / ".env.example"
        self.assertTrue(env_example.is_file())
        content = env_example.read_text(encoding="utf-8")
        self.assertIn("DEEPSEEK_API_KEY=", content)
        self.assertIn("BILIBILI_PROXY=", content)


if __name__ == "__main__":
    unittest.main()
