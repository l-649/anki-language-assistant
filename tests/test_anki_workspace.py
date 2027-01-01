import asyncio
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from anki_app.anki_workspace import AnkiWorkspaceStore
from anki_app.main import app


class AnkiWorkspaceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.database = self.directory / "data" / "anki_workspace.sqlite3"
        self.store = AnkiWorkspaceStore(self.database)
        self.enterContext(patch("anki_app.main.anki_workspace", self.store))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")
        self.addAsyncCleanup(self.client.aclose)

    @staticmethod
    def _candidate(cid: int, term: str, example: str, *, line: int = 1, language: str = "en") -> dict:
        return {
            "id": cid,
            "term": term,
            "example": example,
            "context": example,
            "line": line,
            "language": language,
        }

    async def test_empty_read_does_not_create_database_file(self):
        workspace = await self.client.get("/api/workspace")
        counts = await self.client.get("/api/workspace/counts")
        self.assertEqual(workspace.status_code, 200)
        self.assertEqual(workspace.json()["candidates"], [])
        self.assertEqual(workspace.json()["cards"], [])
        self.assertEqual(counts.status_code, 200)
        self.assertEqual(counts.json(), {"en": 0, "ja": 0})
        self.assertFalse(self.database.exists())

    def test_counts_reuse_unchanged_drafts_and_refresh_after_another_writer(self):
        other = AnkiWorkspaceStore(self.database)
        other.save("ja", {"cards": [[-1, {"entry": "猫"}]]})
        with patch.object(self.store, "_read_row", wraps=self.store._read_row) as read:
            self.assertEqual(self.store.counts(), {"en": 0, "ja": 1})
            self.assertEqual(self.store.counts(), {"en": 0, "ja": 1})
            self.assertEqual(read.call_count, 1)
            other.add_candidates("ja", "語彙.md", [{"term": "犬", "example": "犬がいる。"}])
            self.assertEqual(self.store.counts(), {"en": 0, "ja": 2})
            self.assertEqual(read.call_count, 2)

    async def test_loanword_origin_round_trips_alongside_older_drafts(self):
        draft = {"language": "ja", "entry": "テスト", "loanword_origin": "英语 test"}
        saved = await self.client.put("/api/workspace", json={
            "language": "ja", "cards": [[-1, draft], [-2, {"language": "ja", "entry": "猫"}]],
        })
        self.assertEqual(saved.status_code, 200)
        cards = dict((await self.client.get("/api/workspace?language=ja")).json()["cards"])
        self.assertEqual(cards[-1]["loanword_origin"], "英语 test")
        self.assertEqual(cards[-2]["loanword_origin"], "")

    async def test_position_save_keeps_payload_and_participates_in_conflicts(self):
        initial = self.store.save("ja", {"cards": [[1, {"entry": "犬"}], [-1, {"entry": "猫"}]]})
        version = initial["workspace"]["updated_at"]
        body = {"language": "ja", "activeId": -1, "expected_updated_at": version}
        url = "/api/workspace/position"
        self.assertEqual((await self.client.put(url, json={**body, "activeId": 9})).status_code, 400)
        result = await self.client.put(url, json=body)
        self.assertEqual(result.status_code, 200)
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT updated_at FROM anki_workspaces").fetchone()[0], version)
        current = AnkiWorkspaceStore(self.database).get("ja")
        self.assertEqual(current["activeId"], -1)
        self.assertEqual(current["updated_at"], result.json()["updated_at"])
        self.assertEqual(current["cards"], initial["workspace"]["cards"])
        self.assertEqual((await self.client.put(url, json=body)).status_code, 409)
        stale = await self.client.put("/api/workspace", json={"language": "ja", "expected_updated_at": version})
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["workspace"], current)
        self.store.save("ja", {**current, "activeId": 1}, expected_updated_at=current["updated_at"])
        self.assertEqual(self.store.get("ja")["activeId"], 1)
        self.assertIsNone(self.store.get("en")["activeId"])

    async def test_pending_words_accumulate_and_survive_restart(self):
        first = await self.client.post(
            "/api/workspace/candidates",
            json={
                "language": "en",
                "source_name": "day1.md",
                "candidates": [
                    self._candidate(1, "deep down", "Deep down, I knew it was true.", line=2),
                    self._candidate(2, "give up", "Never give up on your dreams.", line=4),
                ],
            },
        )
        self.assertEqual(first.status_code, 200, first.text)
        body1 = first.json()
        self.assertEqual(body1["added"], 2)
        self.assertEqual(body1["found"], 2)
        self.assertEqual(body1["counts"], {"en": 2, "ja": 0})
        self.assertTrue(self.database.is_file())

        # Simulate closing and relaunching the app with a fresh store instance.
        with patch("anki_app.main.anki_workspace", AnkiWorkspaceStore(self.database)):
            reloaded = await self.client.get("/api/workspace", params={"language": "en"})
            self.assertEqual(reloaded.status_code, 200)
            data = reloaded.json()
            self.assertEqual([item["term"] for item in data["candidates"]], ["deep down", "give up"])
            self.assertEqual(data["selected"], [1, 2])
            self.assertEqual([item["source"] for item in data["candidates"]], ["day1.md", "day1.md"])

            # Next session adds one duplicate (different case) and one new word.
            second = await self.client.post(
                "/api/workspace/candidates",
                json={
                    "language": "en",
                    "source_name": "day2.md",
                    "candidates": [
                        self._candidate(1, "Deep Down", "deep down, i knew it was true.", line=1),
                        self._candidate(2, "come across", "I came across an old letter.", line=3),
                    ],
                },
            )
            self.assertEqual(second.status_code, 200, second.text)
            body2 = second.json()
            self.assertEqual(body2["added"], 1)
            self.assertEqual(body2["found"], 2)
            self.assertEqual(body2["counts"], {"en": 3, "ja": 0})
            self.assertEqual([item["id"] for item in body2["workspace"]["candidates"]], [1, 2, 3])
            self.assertEqual(body2["workspace"]["selected"], [1, 2, 3])
            self.assertEqual(body2["workspace"]["candidates"][2]["source"], "day2.md")

    async def test_languages_stay_isolated_and_header_renders_persisted_counts(self):
        await self.client.post(
            "/api/workspace/candidates",
            json={
                "language": "en",
                "source_name": "clip.md",
                "candidates": [
                    self._candidate(1, "resilient", "She is remarkably resilient."),
                    self._candidate(2, "subtle", "There is a subtle difference."),
                ],
            },
        )
        await self.client.post(
            "/api/workspace/candidates",
            json={
                "language": "ja",
                "source_name": "jp.md",
                "candidates": [
                    self._candidate(1, "気付く", "誰もが気付かぬうちに", language="ja"),
                ],
            },
        )

        counts = (await self.client.get("/api/workspace/counts")).json()
        self.assertEqual(counts, {"en": 2, "ja": 1})

        en_page = await self.client.get("/anki")
        self.assertEqual(en_page.status_code, 200)
        self.assertIn('aria-label="2 项待制卡内容">2</span>', en_page.text)
        self.assertIn(">日语 (1)</option>", en_page.text)

        ja_page = await self.client.get("/anki", headers={"Cookie": "anki-language=ja"})
        self.assertEqual(ja_page.status_code, 200)
        self.assertIn('aria-label="1 项待制卡内容">1</span>', ja_page.text)
        self.assertIn(">英语 (2)</option>", ja_page.text)

    async def test_save_workspace_persists_drafts_manual_cards_and_clears_exported(self):
        payload = {
            "language": "en",
            "candidates": [
                {
                    **self._candidate(1, "figure out", "We need to figure out the cause."),
                    "source": "talk.md",
                },
                {
                    **self._candidate(2, "carry on", "Let us carry on with the plan."),
                    "source": "talk.md",
                },
            ],
            "selected": [1, 999],
            "cards": [
                [
                    1,
                    {
                        "entry": "figure out ",
                        "ipa": "/ˈfɪɡjər aʊt/",
                        "part_of_speech": "动词短语",
                        "meaning": "弄明白",
                        "example": "We need to figure out the cause.",
                        "focus": "figure out",
                        "translation": "我们需要弄明白原因。",
                        "language": "en",
                    },
                ],
                [
                    -1,
                    {
                        "entry": "manual term",
                        "example": "A manual example.",
                        "language": "en",
                    },
                ],
            ],
            "generated": [1],
            "activeId": -1,
            "voiceId": "tide",
        }

        saved = await self.client.put("/api/workspace", json=payload)
        self.assertEqual(saved.status_code, 200, saved.text)
        result = saved.json()
        # 2 candidates + 1 manual card (-1) = 3 pending items
        self.assertEqual(result["counts"], {"en": 3, "ja": 0})
        self.assertEqual(result["workspace"]["selected"], [1])  # 999 normalized out
        self.assertEqual(result["workspace"]["cards"][0][1]["entry"], "figure out ")  # preserves raw editing space
        self.assertEqual(result["workspace"]["activeId"], -1)
        self.assertEqual(result["workspace"]["voiceId"], "tide")

        # After cleaning exported card 1 and manual card -1, candidate 2 remains persisted.
        cleaned = await self.client.put(
            "/api/workspace",
            json={
                "language": "en",
                "expected_updated_at": result["workspace"]["updated_at"],
                "candidates": [payload["candidates"][1]],
                "selected": [],
                "cards": [],
                "generated": [],
                "activeId": None,
                "voiceId": "tide",
            },
        )
        self.assertEqual(cleaned.status_code, 200)
        self.assertEqual(cleaned.json()["counts"], {"en": 1, "ja": 0})

        with patch("anki_app.main.anki_workspace", AnkiWorkspaceStore(self.database)):
            reloaded = (await self.client.get("/api/workspace", params={"language": "en"})).json()
            self.assertEqual([item["term"] for item in reloaded["candidates"]], ["carry on"])
            self.assertEqual(reloaded["cards"], [])

    async def test_concurrent_candidate_additions_do_not_drop_items(self):
        responses = await asyncio.gather(
            *(
                self.client.post(
                    "/api/workspace/candidates",
                    json={
                        "language": "en",
                        "source_name": f"batch-{i}.md",
                        "candidates": [self._candidate(1, f"word{i}", f"Sentence containing word{i}.")],
                    },
                )
                for i in range(6)
            )
        )
        self.assertEqual([r.status_code for r in responses], [200] * 6)
        workspace = (await self.client.get("/api/workspace", params={"language": "en"})).json()
        self.assertEqual(len(workspace["candidates"]), 6)
        self.assertEqual(sorted(item["id"] for item in workspace["candidates"]), [1, 2, 3, 4, 5, 6])

    async def test_stale_and_unversioned_saves_cannot_erase_a_new_candidate(self):
        first = await self.client.put("/api/workspace", json={"voiceId": "tide"})
        self.assertEqual(first.status_code, 200)
        stale = first.json()["workspace"]
        added = await self.client.post(
            "/api/workspace/candidates",
            json={"candidates": [self._candidate(1, "listen", "I listen every day.")]},
        )
        self.assertEqual(added.status_code, 200)
        for version in ({}, {"expected_updated_at": stale["updated_at"]}):
            rejected = await self.client.put("/api/workspace", json={**stale, **version})
            self.assertEqual(rejected.status_code, 409)
            self.assertEqual(rejected.json()["workspace"]["candidates"][0]["term"], "listen")

        current = rejected.json()["workspace"]
        saved = await self.client.put("/api/workspace?compact=true", json={
            **current, "voiceId": "stella", "expected_updated_at": current["updated_at"],
        })
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(set(saved.json()), {"updated_at", "counts"})
        self.assertEqual(saved.json()["counts"]["en"], 1)

    async def test_deleted_candidate_id_is_not_reused_after_restart(self):
        first = self.store.add_candidates("en", "old.md", [self._candidate(1, "old", "Old text.")])
        version = first["workspace"]["updated_at"]
        self.store.save("en", {}, expected_updated_at=version)
        reopened = AnkiWorkspaceStore(self.database)
        second = reopened.add_candidates("en", "new.md", [self._candidate(1, "new", "New text.")])
        self.assertEqual(second["workspace"]["candidates"][0]["id"], 2)

    async def test_picker_searches_beyond_first_page_and_saves_only_selected_ids(self):
        source = "\n\n".join(f"I marked **word{i:03}** in context {i:03}." for i in range(301))
        opened = await self.client.post("/api/candidate-picker", files={"markdown": ("corpus.md", source.encode())})
        self.assertEqual(opened.status_code, 201, opened.text)
        first = opened.json()
        url = f"/api/candidate-picker/{first['id']}"
        self.addAsyncCleanup(self.client.delete, url)
        self.assertEqual((first["total"], first["pages"], len(first["candidates"])), (301, 11, 30))
        self.assertNotIn("context", first["candidates"][0])
        self.assertFalse(self.database.exists())
        last = await self.client.get(url, params={"page": 99})
        self.assertEqual((last.json()["page"], last.json()["candidates"][0]["term"]), (11, "word300"))
        found = (await self.client.get(url, params={"query": "CONTEXT 300"})).json()
        self.assertEqual((found["filtered"], found["candidates"][0]["id"]), (1, 301))

        invalid = await self.client.post(f"{url}/save", json={"ids": [1, 302]})
        self.assertEqual(invalid.status_code, 400)
        self.assertFalse(self.database.exists())
        saved = await self.client.post(f"{url}/save", json={"ids": [301, 1, 1]})
        self.assertEqual(saved.json(), {"added": 2, "found": 2, "counts": {"en": 2, "ja": 0}})
        workspace = self.store.get("en")
        self.assertEqual([row["term"] for row in workspace["candidates"]], ["word000", "word300"])
        self.assertEqual(workspace["candidates"][1]["context"], "I marked word300 in context 300.")
        self.assertEqual((await self.client.delete(url)).status_code, 204)
        self.assertEqual((await self.client.get(url)).status_code, 404)

    async def test_database_failure_returns_503_and_pages_still_render(self):
        self.database.parent.write_text("blocks directory creation", encoding="utf-8")
        with self.assertLogs("anki_app.main", level="ERROR"):
            rejected = await self.client.post(
                "/api/workspace/candidates",
                json={
                    "language": "en",
                    "source_name": "test.md",
                    "candidates": [self._candidate(1, "retry", "Please retry later.")],
                },
            )
        self.assertEqual(rejected.status_code, 503)
        self.assertIn("无法访问本地待制卡存储", rejected.json()["detail"])

        # HTML page should still render cleanly even when DB path is unavailable.
        page = await self.client.get("/anki")
        self.assertEqual(page.status_code, 200)

        self.database.parent.unlink()
        recovered = await self.client.post(
            "/api/workspace/candidates",
            json={
                "language": "en",
                "source_name": "test.md",
                "candidates": [self._candidate(1, "retry", "Please retry later.")],
            },
        )
        self.assertEqual(recovered.status_code, 200, recovered.text)
        self.assertEqual(recovered.json()["added"], 1)

    async def test_patch_workspace_updates_only_changed_cards_and_enforces_conflicts(self):
        # Empty workspace accepts an initial patch directly.
        first = await self.client.patch(
            "/api/workspace",
            json={
                "language": "ja",
                "expected_updated_at": None,
                "upsert_candidates": [
                    {**self._candidate(1, "気付く", "誰もが気付かぬうちに", language="ja"), "source": "a.md"},
                    {**self._candidate(2, "覚える", "言葉を覚える。", language="ja"), "source": "a.md"},
                ],
                "upsert_cards": [
                    [1, {"language": "ja", "entry": "気付く", "example": "誰もが気付かぬうちに", "meaning": "注意到"}],
                    [2, {"language": "ja", "entry": "覚える", "example": "言葉を覚える。", "meaning": "记住"}],
                ],
                "add_selected": [1, 2],
                "add_generated": [1],
                "activeId": 1,
                "voiceId": "stella",
            },
        )
        self.assertEqual(first.status_code, 200, first.text)
        version1 = first.json()["workspace"]["updated_at"]

        # Position-only update still participates in patch conflict checking.
        moved = await self.client.put(
            "/api/workspace/position",
            json={"language": "ja", "activeId": 2, "expected_updated_at": version1},
        )
        self.assertEqual(moved.status_code, 200)
        version2 = moved.json()["updated_at"]

        # Stale patch using pre-position version returns 409 with current workspace.
        stale = await self.client.patch(
            "/api/workspace?compact=true",
            json={
                "language": "ja",
                "expected_updated_at": version1,
                "upsert_cards": [[2, {"language": "ja", "entry": "覚える", "meaning": "记住；学会"}]],
            },
        )
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["workspace"]["activeId"], 2)

        # Patching only card 2 preserves card 1, candidates, order, and activeId (omitted).
        edited = await self.client.patch(
            "/api/workspace?compact=true",
            json={
                "language": "ja",
                "expected_updated_at": version2,
                "upsert_cards": [
                    [2, {"language": "ja", "entry": "覚える", "example": "言葉を覚える。", "meaning": "记住；学会"}],
                ],
                "add_generated": [2],
                "remove_selected": [1],
                "voiceId": "tide",
            },
        )
        self.assertEqual(edited.status_code, 200, edited.text)
        self.assertEqual(set(edited.json()), {"updated_at", "counts"})
        self.assertEqual(edited.json()["counts"], {"en": 0, "ja": 2})
        version3 = edited.json()["updated_at"]

        state = (await self.client.get("/api/workspace?language=ja")).json()
        self.assertEqual([cid for cid, _ in state["cards"]], [1, 2])
        self.assertEqual(state["cards"][0][1]["meaning"], "注意到")
        self.assertEqual(state["cards"][1][1]["meaning"], "记住；学会")
        self.assertEqual(state["selected"], [2])
        self.assertEqual(state["generated"], [1, 2])
        self.assertEqual(state["activeId"], 2)
        self.assertEqual(state["voiceId"], "tide")

        # Deleting cards and explicitly setting activeId to null works cleanly.
        deleted = await self.client.patch(
            "/api/workspace",
            json={
                "language": "ja",
                "expected_updated_at": version3,
                "delete_cards": [1, 2],
                "delete_candidates": [1],
                "remove_generated": [1, 2],
                "activeId": None,
            },
        )
        self.assertEqual(deleted.status_code, 200, deleted.text)
        ws = deleted.json()["workspace"]
        self.assertEqual(ws["cards"], [])
        self.assertEqual([item["id"] for item in ws["candidates"]], [2])
        self.assertEqual(ws["generated"], [])
        self.assertIsNone(ws["activeId"])


if __name__ == "__main__":
    unittest.main()
