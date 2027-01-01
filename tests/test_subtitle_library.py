import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import httpx

from anki_app.main import PROJECT_DIR, app
from anki_app.subtitle_library import SubtitleLibrary
from anki_app.video_jobs import VideoJobs
from anki_app.video_markdown import Cue
from anki_app.video_media import MediaTools, Stream, Video


class SubtitleLibraryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.database = self.directory / "data" / "subtitles.sqlite3"
        self.library = SubtitleLibrary(self.database)
        self.enterContext(patch("anki_app.main.subtitle_library", self.library))
        self.jobs = VideoJobs(PROJECT_DIR)
        self.addCleanup(self.jobs.shutdown)
        self.tools = Mock(spec=MediaTools)
        self.tools.ffmpeg = "ffmpeg"
        self.jobs.tools = self.tools
        self.enterContext(patch("anki_app.main.video_jobs", self.jobs))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")
        self.addAsyncCleanup(self.client.aclose)

    async def finished_job(self, *, remote=False):
        if remote:
            link = "https://www.bilibili.com/video/BV1jJStYBEZo/?p=2"
            with patch("anki_app.video_jobs.open_bilibili") as open_video:
                video = open_video.return_value.__enter__.return_value
                video.title = "Bilibili sample, part 2"
                video.english_subtitles.return_value = [Cue(1325, 3420, "An English subtitle.")]
                response = await self.client.post("/api/video/jobs/bilibili", json={"url": link})
                return await self.wait_for_result(response)

        self.tools.probe.return_value = Video((Stream(0, "eng", "", False),), None, 4)
        self.tools.extract_subtitles.return_value = "1\n00:00:01,325 --> 00:00:03,420\nAn English subtitle.\n"
        response = await self.client.post("/api/video/jobs", files={"video": ("本地示例.mkv", b"video")})
        return await self.wait_for_result(response)

    async def wait_for_result(self, response):
        self.assertEqual(response.status_code, 202, response.text)
        identifier = response.json()["id"]
        async with asyncio.timeout(5):
            while True:
                response = await self.client.get(f"/api/video/jobs/{identifier}")
                response.raise_for_status()
                result = response.json()
                if result["state"] == "ready":
                    return result
                self.assertNotIn(result["state"], {"failed", "selecting"}, result["message"])
                await asyncio.sleep(0.02)

    async def test_partial_edit_checks_version_and_preserves_original_unicode(self):
        original = "今日🌸は晴れです。"
        doc = self.library.append_document("ja", original, source="paste", identifier=None, title="春")
        url = "/api/video/library/" + doc["id"]
        edit = {"reading": {"start": 4, "end": 6, "text": "**晴れ**"}, "update_only": True}
        self.assertEqual((await self.client.put(url, json=edit)).status_code, 400)
        edit["expected_saved_at"] = doc["saved_at"]
        invalid = {**edit, "reading": {"start": 1, "end": 100, "text": ""}}
        self.assertEqual((await self.client.put(url, json=invalid)).status_code, 400)
        self.assertEqual((await self.client.put(url, json=edit)).status_code, 200)
        self.assertEqual((await self.client.put(url, json=edit)).status_code, 409)
        documents = (await self.client.get(url)).json()["documents"]
        self.assertEqual(documents["reading"], "今日🌸は**晴れ**です。")
        self.assertEqual(documents["original_reading"], original)
        self.assertEqual(self.library.list_entries("en"), [])

    async def test_saved_candidate_picker_reads_the_requested_revision_without_upload(self):
        doc = self.library.append_document(
            "ja", "**今日**は晴れです。", source="paste", identifier=None, title="天気",
        )
        library_url = "/api/video/library/" + doc["id"]
        url = library_url + "/candidate-picker"
        params = {"expected_saved_at": doc["saved_at"]}
        picker = await self.client.post(url, params=params)
        self.assertEqual(picker.status_code, 201, picker.text)
        try:
            self.assertEqual([item["term"] for item in picker.json()["candidates"]], ["今日"])
            changed = await self.client.put(library_url, json={
                "reading": "今日は**晴れ**です。", "update_only": True, **params,
            })
            self.assertEqual(changed.status_code, 200)
            self.assertEqual((await self.client.post(url, params=params)).status_code, 409)
        finally:
            await self.client.delete("/api/candidate-picker/" + picker.json()["id"])

    async def test_exit_save_racing_manual_save_only_accepts_known_versions(self):
        for manual_first in (True, False):
            doc = self.library.append_document("ja", "初稿", source="paste", identifier=None, title="試験")
            url = "/api/video/library/" + doc["id"]
            manual = {"reading": "手动", "expected_saved_at": doc["saved_at"], "update_only": True}
            latest = {**manual, "reading": "退出时", "previous_submission": "手动"}
            if manual_first:
                self.assertEqual((await self.client.put(url, json=manual)).status_code, 200)
                edit = {**latest, "reading": {"start": 0, "end": 1, "text": "误"}}
                self.assertEqual((await self.client.put(url, json=edit)).status_code, 409)
            self.assertEqual((await self.client.put(url, json=latest)).status_code, 200)
            self.assertEqual((await self.client.put(url, json=manual)).status_code, 409)
            self.assertEqual((await self.client.put(url, json={**latest, "reading": "旧稿"})).status_code, 409)
            self.assertEqual(self.library.get(doc["id"])["documents"]["reading"], "退出时")

    async def test_saves_edited_reading_and_both_originals_from_each_source(self):
        local = await self.finished_job()
        remote = await self.finished_job(remote=True)
        self.assertFalse(self.database.exists())
        library_page = await self.client.get("/video/library")
        self.assertIn("暂无已保存的资料", library_page.text)
        self.assertNotIn(local["title"], library_page.text)

        for job in (local, remote):
            with self.subTest(source=job["source"]):
                entry_url = f"/api/video/library/{job['id']}"
                self.assertEqual((await self.client.get(entry_url)).status_code, 404)
                original = job["documents"]["reading"]
                edited = original.replace("English subtitle", "**English subtitle**")
                response = await self.client.put(entry_url, json={"reading": edited})
                self.assertEqual(response.status_code, 200, response.text)
                saved = (await self.client.get(entry_url)).json()
                self.assertEqual(saved["saved_at"], response.json()["saved_at"])
                self.assertEqual(saved["title"], job["title"])
                self.assertEqual(saved["source"], job["source"])
                self.assertEqual(saved["url"], job["url"])
                self.assertEqual(saved["documents"], {
                    "reading": edited,
                    "original_reading": original,
                    "subtitles": job["documents"]["subtitles"],
                })
                self.assertIn("00:00:01.325 → 00:00:03.420", saved["documents"]["subtitles"])

        library_page = await self.client.get("/video/library")
        self.assertLess(library_page.text.index(remote["title"]), library_page.text.index(local["title"]))
        self.assertIn("https://www.bilibili.com/video/BV1jJStYBEZo/?p=2", library_page.text)
        detail_page = await self.client.get("/video", params={"saved": remote["id"]})
        self.assertIn(f'data-saved-id="{remote["id"]}"', detail_page.text)
        self.assertNotIn('id="video-upload"', detail_page.text)

    async def test_repeated_saves_restart_and_delete(self):
        job = await self.finished_job()
        identifier = job["id"]
        entry_url = f"/api/video/library/{identifier}"
        saves = await asyncio.gather(*(
            self.client.put(entry_url, json={"reading": f"Saved version {index}"})
            for index in range(3)
        ))
        self.assertEqual([response.status_code for response in saves], [200, 200, 200])
        self.assertEqual([entry["id"] for entry in self.library.list_entries()], [identifier])

        restarted_jobs = VideoJobs(PROJECT_DIR)
        self.addCleanup(restarted_jobs.shutdown)
        with (
            patch("anki_app.main.subtitle_library", SubtitleLibrary(self.database)),
            patch("anki_app.main.video_jobs", restarted_jobs),
        ):
            self.assertEqual((await self.client.get(f"/api/video/jobs/{identifier}")).status_code, 404)
            self.assertEqual((await self.client.get(entry_url)).status_code, 200)
            response = await self.client.put(entry_url, json={"reading": "**Saved after restarting**", "update_only": True})
            self.assertEqual(response.status_code, 200, response.text)
            saved = (await self.client.get(entry_url)).json()["documents"]
            self.assertEqual(saved["reading"], "**Saved after restarting**")
            self.assertEqual(saved["original_reading"], job["documents"]["reading"])
            self.assertEqual(saved["subtitles"], job["documents"]["subtitles"])

        self.assertEqual((await self.client.delete(entry_url)).status_code, 200)
        self.assertEqual((await self.client.get(entry_url)).status_code, 404)
        stale_edit = await self.client.put(entry_url, json={"reading": "Stale edit", "update_only": True})
        self.assertEqual(stale_edit.status_code, 404)
        self.assertEqual(self.library.list_entries(), [])

    async def test_rejects_unfinished_and_expired_tasks(self):
        entry_url = "/api/video/library/missing"
        with patch.object(self.jobs, "status", return_value={"state": "transcribing"}):
            unfinished = await self.client.put(entry_url, json={"reading": "Draft"})
        expired = await self.client.put(entry_url, json={"reading": "Draft"})
        self.assertEqual(unfinished.status_code, 409)
        self.assertIn("完成后", unfinished.json()["detail"])
        self.assertEqual(expired.status_code, 404)
        self.assertIn("过期", expired.json()["detail"])
        self.assertEqual(self.library.list_entries(), [])

    async def test_image_and_paste_share_document_storage(self):
        url = "/api/library/documents"
        payload = {"source": "image", "title": "写真.md", "language": "ja", "markdown": "写真です。"}
        created = await self.client.post(url, json=payload)
        identifier = created.json()["id"]
        paste = {"source": "paste", "language": "ja", "markdown": "**追加**です。", "title": "原文"}
        new = await self.client.post(url, json=paste)
        self.assertEqual(self.library.get(new.json()["id"])["source"], "paste")
        paste["identifier"] = identifier
        wrong = await self.client.post(url, json={**paste, "language": "en"})
        self.assertEqual(wrong.status_code, 404)
        appended = await self.client.post(url, json=paste)
        self.assertEqual(appended.status_code, 200)
        saved = self.library.get(identifier)
        self.assertEqual((saved["title"], saved["source"]), ("写真", "image"))
        for field in ("reading", "original_reading"):
            self.assertEqual(saved["documents"][field], "写真です。\n\n**追加**です。")
        self.assertIn('id="image-library"', (await self.client.get("/image")).text)

    async def test_translation_document_and_concurrent_appends(self):
        url = "/api/translate/library"
        created = await self.client.post(url, json={
            "language": "en", "title": "中文译文.md", "markdown": "First sentence.\n",
        })
        self.assertEqual(created.status_code, 200, created.text)
        identifier = created.json()["id"]
        entry_url = f"/api/video/library/{identifier}"
        self.assertIn("中文译文.md", (await self.client.get("/video/library")).text)
        entries = (await self.client.get("/api/video/library?language=en")).json()
        self.assertEqual([(item["id"], item["title"]) for item in entries], [(identifier, "中文译文")])
        self.assertEqual((await self.client.get("/api/video/library?language=ja")).json(), [])

        saved = await self.client.put(entry_url, json={
            "reading": "**First** sentence.", "expected_saved_at": created.json()["saved_at"], "update_only": True,
        })
        payload = {"language": "en", "identifier": identifier}
        sentences = ["A **second** sentence.", "Another sentence."]
        responses = await asyncio.gather(*(
            self.client.post(url, json={**payload, "markdown": sentence}) for sentence in sentences
        ))
        self.assertTrue(all(response.status_code == 200 for response in responses))
        stale = await self.client.put(entry_url, json={
            "reading": "Old copy", "expected_saved_at": saved.json()["saved_at"], "update_only": True,
        })
        self.assertEqual(stale.status_code, 409)
        entry = SubtitleLibrary(self.database).get(identifier)
        self.assertEqual(entry["source"], "translation")
        documents = entry["documents"]
        self.assertEqual(documents["subtitles"], "")
        first, *appended = documents["reading"].split("\n\n")
        self.assertEqual(first, "**First** sentence.")
        self.assertCountEqual(appended, sentences)
        self.assertEqual(documents["original_reading"], "\n\n".join(["First sentence.", *appended]))

    async def test_append_to_existing_video_preserves_subtitles_and_rejects_invalid_targets(self):
        job = await self.finished_job()
        identifier = job["id"]
        entry_url = f"/api/video/library/{identifier}"
        await self.client.put(entry_url, json={"reading": "Existing **marks**."})
        url = "/api/translate/library"
        payload = {"language": "en", "identifier": identifier, "markdown": "New text."}
        for overrides, status in [
            ({"language": "ja"}, 404), ({"identifier": "missing"}, 404),
            ({"identifier": None, "title": " .md"}, 400), ({"markdown": "  \n"}, 400),
        ]:
            response = await self.client.post(url, json={**payload, **overrides})
            self.assertEqual(response.status_code, status)
        self.assertEqual((await self.client.post(url, json=payload)).status_code, 200)
        saved = self.library.get(identifier)
        self.assertEqual(saved["source"], job["source"])
        self.assertEqual(saved["documents"]["subtitles"], job["documents"]["subtitles"])
        self.assertEqual(saved["documents"]["reading"], "Existing **marks**.\n\nNew text.")
        self.assertEqual(len(self.library.list_entries()), 1)

    async def test_corpus_and_reader_controls(self):
        library = await self.client.get("/video/library")
        self.assertIn("英语语料库", library.text)
        for path in ("/video?saved=test", "/video", "/translate", "/image", "/anki"):
            page = await self.client.get(path)
            self.assertIn("全屏阅读", page.text)
            self.assertIn("标记生词", page.text)
            self.assertNotIn("已标词汇", page.text)
            self.assertNotIn("视频资料库", page.text)

    async def test_database_failure_allows_retry(self):
        job = await self.finished_job()
        entry_url = f"/api/video/library/{job['id']}"
        self.database.parent.write_text("This file blocks database creation.", encoding="utf-8")
        with self.assertLogs("anki_app.main", level="ERROR"):
            rejected = await self.client.put(entry_url, json={"reading": "**Retry me**"})
            unavailable = await self.client.get("/video/library")
        self.assertEqual(rejected.status_code, 503)
        self.assertIn("无法访问本地语料库", rejected.json()["detail"])
        self.assertEqual(unavailable.status_code, 503)
        self.database.parent.unlink()

        self.assertEqual((await self.client.get(entry_url)).status_code, 404)
        response = await self.client.put(entry_url, json={"reading": "**Retry me**"})
        self.assertEqual(response.status_code, 200, response.text)
        response = await self.client.get(entry_url)
        self.assertEqual(response.json()["documents"]["reading"], "**Retry me**")
