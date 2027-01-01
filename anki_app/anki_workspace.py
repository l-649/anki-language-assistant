"""Local SQLite persistence for the Anki pending vocabulary list and card editor workspace."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .cards import WorkspaceCard
from .languages import Language


DEFAULT_VOICE = "stella"
VALID_VOICES = frozenset({"stella", "tide"})
CARD_FIELDS = tuple(field for field in WorkspaceCard.model_fields if field != "language")


class WorkspaceUnavailable(Exception):
    """Raised when the local Anki workspace database cannot be accessed."""


class WorkspaceConflict(Exception):
    def __init__(self, workspace: dict[str, Any]) -> None:
        super().__init__("待制卡清单已有更新，请同步后再保存。")
        self.workspace = workspace


def empty_workspace() -> dict[str, Any]:
    return {
        "candidates": [],
        "selected": [],
        "cards": [],
        "generated": [],
        "activeId": None,
        "voiceId": DEFAULT_VOICE,
        "updated_at": None,
    }


def _clean_language(value: Any, fallback: Language) -> Language:
    return "ja" if value == "ja" else ("en" if value == "en" else fallback)


def _normalize_candidate(item: Any, language: Language) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    raw_id = item.get("id")
    if isinstance(raw_id, bool) or not isinstance(raw_id, int) or raw_id < 1:
        return None
    term = str(item.get("term", ""))
    example = str(item.get("example", ""))
    context = str(item.get("context", example))
    raw_line = item.get("line", 1)
    line = raw_line if isinstance(raw_line, int) and not isinstance(raw_line, bool) and raw_line >= 1 else 1
    source = str(item.get("source") or "未命名材料")
    return {
        "id": raw_id,
        "term": term,
        "example": example,
        "context": context,
        "line": line,
        "language": _clean_language(item.get("language"), language),
        "source": source,
    }


def _normalize_card(raw_card: Any, language: Language) -> dict[str, Any]:
    data = raw_card if isinstance(raw_card, dict) else {}
    card: dict[str, Any] = {field: str(data.get(field, "") or "") for field in CARD_FIELDS}
    card["language"] = _clean_language(data.get("language"), language)
    return card


def normalize_workspace(
    language: Language,
    data: dict[str, Any] | None,
    *,
    updated_at: str | None = None,
) -> dict[str, Any]:
    if not isinstance(data, dict):
        result = empty_workspace()
        result["updated_at"] = updated_at
        return result

    candidates: list[dict[str, Any]] = []
    seen_candidate_ids: set[int] = set()
    for item in data.get("candidates") or []:
        normalized = _normalize_candidate(item, language)
        if normalized is None or normalized["id"] in seen_candidate_ids:
            continue
        seen_candidate_ids.add(normalized["id"])
        candidates.append(normalized)

    selected: list[int] = []
    seen_selected: set[int] = set()
    for raw_id in data.get("selected") or []:
        if isinstance(raw_id, bool) or not isinstance(raw_id, int):
            continue
        if raw_id in seen_candidate_ids and raw_id not in seen_selected:
            seen_selected.add(raw_id)
            selected.append(raw_id)

    cards: list[list[Any]] = []
    seen_card_ids: set[int] = set()
    for entry in data.get("cards") or []:
        if not isinstance(entry, (list, tuple)) or len(entry) != 2:
            continue
        raw_id, raw_card = entry
        if isinstance(raw_id, bool) or not isinstance(raw_id, int) or raw_id == 0:
            continue
        if raw_id in seen_card_ids:
            continue
        seen_card_ids.add(raw_id)
        cards.append([raw_id, _normalize_card(raw_card, language)])

    generated: list[int] = []
    seen_generated: set[int] = set()
    valid_generated_ids = seen_candidate_ids | seen_card_ids
    for raw_id in data.get("generated") or []:
        if isinstance(raw_id, bool) or not isinstance(raw_id, int):
            continue
        if raw_id in valid_generated_ids and raw_id not in seen_generated:
            seen_generated.add(raw_id)
            generated.append(raw_id)

    raw_active = data.get("activeId")
    active_id = (
        raw_active
        if isinstance(raw_active, int) and not isinstance(raw_active, bool) and raw_active in seen_card_ids
        else None
    )

    raw_voice = data.get("voiceId")
    voice_id = raw_voice if isinstance(raw_voice, str) and raw_voice in VALID_VOICES else DEFAULT_VOICE

    return {
        "candidates": candidates,
        "selected": selected,
        "cards": cards,
        "generated": generated,
        "activeId": active_id,
        "voiceId": voice_id,
        "updated_at": updated_at,
    }


def workspace_pending_count(workspace: dict[str, Any]) -> int:
    candidates = workspace.get("candidates") or []
    cards = workspace.get("cards") or []
    manual_cards = sum(1 for entry in cards if isinstance(entry, (list, tuple)) and len(entry) == 2 and isinstance(entry[0], int) and entry[0] < 0)
    return len(candidates) + manual_cards


def _candidate_key(term: str, example: str) -> tuple[str, str]:
    return (term.lower(), example.lower())


class AnkiWorkspaceStore:
    """Persists per-language pending vocabulary candidates and card drafts in SQLite."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._counts_by_language: dict[str, tuple[str, int]] = {}

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.path)) as connection, connection:
                connection.row_factory = sqlite3.Row
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS anki_workspaces (
                        language TEXT PRIMARY KEY,
                        payload TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                connection.execute("""
                    CREATE TABLE IF NOT EXISTS anki_positions (
                        language TEXT PRIMARY KEY,
                        workspace_revision TEXT NOT NULL,
                        active_id INTEGER NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                """)
                yield connection
        except (OSError, sqlite3.Error) as error:
            raise WorkspaceUnavailable("无法访问本地待制卡存储，请检查磁盘空间和读写权限后重试。") from error

    # A full save (including one from an older app) supersedes the position.
    _WORKSPACE_JOIN = """
        FROM anki_workspaces AS w LEFT JOIN anki_positions AS p
          ON w.language = p.language AND w.updated_at = p.workspace_revision
        WHERE w.language = ?
    """

    def _read_row(self, connection: sqlite3.Connection, language: Language) -> dict[str, Any]:
        row = connection.execute(
            "SELECT w.payload, p.active_id, coalesce(p.updated_at, w.updated_at) AS updated_at " + self._WORKSPACE_JOIN,
            (language,),
        ).fetchone()
        if row is None:
            return {**empty_workspace(), "_next_candidate_id": 1}
        try:
            raw = json.loads(row["payload"])
        except ValueError:
            raw = None
        if row["active_id"] is not None and isinstance(raw, dict):
            raw["activeId"] = row["active_id"]
        workspace = normalize_workspace(language, raw, updated_at=row["updated_at"])
        next_id = (raw or {}).get("_next_candidate_id") if isinstance(raw, dict) else None
        workspace["_next_candidate_id"] = max(
            self._next_id(workspace), next_id if type(next_id) is int else 1,
        )
        return workspace

    @staticmethod
    def _next_id(workspace: dict[str, Any]) -> int:
        max_candidate = max((item["id"] for item in workspace["candidates"]), default=0)
        max_card = max((item[0] for item in workspace["cards"]), default=0)
        return max(max_candidate, max_card) + 1

    def _read_counts(self, connection: sqlite3.Connection) -> dict[str, int]:
        counts = {"en": 0, "ja": 0}
        # Use the same revision as conflict detection. Only load drafts on a cache miss.
        for language, revision in connection.execute("SELECT language, updated_at FROM anki_workspaces"):
            if language not in counts:
                continue
            cached = self._counts_by_language.get(language)
            if cached is None or cached[0] != revision:
                workspace = self._read_row(connection, language)
                cached = (revision, workspace_pending_count(workspace))
                self._counts_by_language[language] = cached
            counts[language] = cached[1]
        return counts

    def _write_row(self, connection: sqlite3.Connection, language: Language, workspace: dict[str, Any]) -> str:
        updated_at = datetime.now(UTC).isoformat(timespec="microseconds")
        stored = {key: value for key, value in workspace.items() if key != "updated_at"}
        connection.execute(
            """
            INSERT INTO anki_workspaces (language, payload, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(language) DO UPDATE SET
                payload = excluded.payload,
                updated_at = excluded.updated_at
            """,
            (language, json.dumps(stored, ensure_ascii=False), updated_at),
        )
        self._counts_by_language[language] = (updated_at, workspace_pending_count(workspace))
        return updated_at

    def get(self, language: Language) -> dict[str, Any]:
        if not self.path.exists():
            return empty_workspace()
        with self._connection() as connection:
            workspace = self._read_row(connection, language)
            del workspace["_next_candidate_id"]
            return workspace

    def counts(self) -> dict[str, int]:
        if not self.path.exists():
            return {"en": 0, "ja": 0}
        with self._connection() as connection:
            connection.execute("BEGIN")
            return self._read_counts(connection)

    def save_position(self, language: Language, active_id: int, expected_updated_at: str) -> dict[str, Any]:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT w.updated_at AS workspace_revision, coalesce(p.updated_at, w.updated_at) AS revision "
                + self._WORKSPACE_JOIN, (language,),
            ).fetchone()
            if row is None or row["revision"] != expected_updated_at:
                current = self._read_row(connection, language)
                del current["_next_candidate_id"]
                raise WorkspaceConflict(current)
            exists = connection.execute("""
                SELECT 1 FROM anki_workspaces AS w, json_each(w.payload, '$.cards') AS card
                WHERE w.language = ? AND json_extract(card.value, '$[0]') = ? LIMIT 1
            """, (language, active_id)).fetchone()
            if not exists:
                raise ValueError("当前卡片不存在，请重新选择。")
            updated_at = datetime.now(UTC).isoformat(timespec="microseconds")
            connection.execute("""
                INSERT OR REPLACE INTO anki_positions (language, workspace_revision, active_id, updated_at)
                VALUES (?, ?, ?, ?)
            """, (language, row["workspace_revision"], active_id, updated_at))
            return {"updated_at": updated_at, "counts": self._read_counts(connection)}

    def save(
        self, language: Language, payload: dict[str, Any], *, expected_updated_at: str | None = None,
        compact: bool = False,
    ) -> dict[str, Any]:
        normalized = normalize_workspace(language, payload)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            current = self._read_row(connection, language)
            next_id = current.pop("_next_candidate_id")
            if current["updated_at"] != expected_updated_at:
                raise WorkspaceConflict(current)
            normalized["_next_candidate_id"] = max(next_id, self._next_id(normalized))
            updated_at = self._write_row(connection, language, normalized)
            normalized["updated_at"] = updated_at
            counts = self._read_counts(connection)
        del normalized["_next_candidate_id"]
        if compact:
            return {"updated_at": updated_at, "counts": counts}
        return {"workspace": normalized, "counts": counts}

    def patch(
        self,
        language: Language,
        changes: dict[str, Any],
        *,
        expected_updated_at: str | None = None,
        compact: bool = False,
    ) -> dict[str, Any]:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            current = self._read_row(connection, language)
            next_id = current.pop("_next_candidate_id")
            if current["updated_at"] != expected_updated_at:
                raise WorkspaceConflict(current)

            delete_candidates = {
                raw_id
                for raw_id in (changes.get("delete_candidates") or [])
                if isinstance(raw_id, int) and not isinstance(raw_id, bool)
            }
            candidates = [item for item in current["candidates"] if item["id"] not in delete_candidates]
            candidate_index = {item["id"]: index for index, item in enumerate(candidates)}
            for raw_item in changes.get("upsert_candidates") or []:
                item = _normalize_candidate(raw_item, language)
                if item is None:
                    continue
                if item["id"] in candidate_index:
                    candidates[candidate_index[item["id"]]] = item
                else:
                    candidate_index[item["id"]] = len(candidates)
                    candidates.append(item)

            delete_cards = {
                raw_id
                for raw_id in (changes.get("delete_cards") or [])
                if isinstance(raw_id, int) and not isinstance(raw_id, bool)
            }
            cards = [entry for entry in current["cards"] if entry[0] not in delete_cards]
            card_index = {entry[0]: index for index, entry in enumerate(cards)}
            for entry in changes.get("upsert_cards") or []:
                if not isinstance(entry, (list, tuple)) or len(entry) != 2:
                    continue
                raw_id, raw_card = entry
                if isinstance(raw_id, bool) or not isinstance(raw_id, int) or raw_id == 0:
                    continue
                normalized_card = _normalize_card(raw_card, language)
                if raw_id in card_index:
                    cards[card_index[raw_id]] = [raw_id, normalized_card]
                else:
                    card_index[raw_id] = len(cards)
                    cards.append([raw_id, normalized_card])

            remove_selected = {
                raw_id
                for raw_id in (changes.get("remove_selected") or [])
                if isinstance(raw_id, int) and not isinstance(raw_id, bool)
            }
            selected = [raw_id for raw_id in current["selected"] if raw_id not in remove_selected]
            seen_selected = set(selected)
            for raw_id in changes.get("add_selected") or []:
                if isinstance(raw_id, int) and not isinstance(raw_id, bool) and raw_id not in seen_selected:
                    seen_selected.add(raw_id)
                    selected.append(raw_id)

            remove_generated = {
                raw_id
                for raw_id in (changes.get("remove_generated") or [])
                if isinstance(raw_id, int) and not isinstance(raw_id, bool)
            }
            generated = [raw_id for raw_id in current["generated"] if raw_id not in remove_generated]
            seen_generated = set(generated)
            for raw_id in changes.get("add_generated") or []:
                if isinstance(raw_id, int) and not isinstance(raw_id, bool) and raw_id not in seen_generated:
                    seen_generated.add(raw_id)
                    generated.append(raw_id)

            merged = {
                "candidates": candidates,
                "selected": selected,
                "cards": cards,
                "generated": generated,
                "activeId": changes["activeId"] if "activeId" in changes else current["activeId"],
                "voiceId": changes["voiceId"] if "voiceId" in changes else current["voiceId"],
            }
            normalized = normalize_workspace(language, merged)
            normalized["_next_candidate_id"] = max(next_id, self._next_id(normalized))
            updated_at = self._write_row(connection, language, normalized)
            normalized["updated_at"] = updated_at
            counts = self._read_counts(connection)
        del normalized["_next_candidate_id"]
        if compact:
            return {"updated_at": updated_at, "counts": counts}
        return {"workspace": normalized, "counts": counts}

    def add_candidates(
        self,
        language: Language,
        source_name: str,
        candidates: list[dict[str, Any]],
        *,
        compact: bool = False,
    ) -> dict[str, Any]:
        source = (source_name or "").strip() or "未命名材料"
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            workspace = self._read_row(connection, language)
            seen = {_candidate_key(item["term"], item["example"]) for item in workspace["candidates"]}
            next_id = workspace["_next_candidate_id"]

            added_items: list[dict[str, Any]] = []
            for item in candidates:
                term = str(item.get("term", ""))
                example = str(item.get("example", ""))
                key = _candidate_key(term, example)
                if key in seen:
                    continue
                seen.add(key)
                raw_line = item.get("line", 1)
                line = raw_line if isinstance(raw_line, int) and not isinstance(raw_line, bool) and raw_line >= 1 else 1
                added_items.append(
                    {
                        "id": next_id,
                        "term": term,
                        "example": example,
                        "context": str(item.get("context", example)),
                        "line": line,
                        "language": language,
                        "source": source,
                    }
                )
                next_id += 1

            if added_items:
                workspace["candidates"].extend(added_items)
                workspace["selected"].extend(item["id"] for item in added_items)
                workspace["_next_candidate_id"] = next_id
                workspace["updated_at"] = self._write_row(connection, language, workspace)

            counts = self._read_counts(connection)

        result = {
            "added": len(added_items),
            "found": len(candidates),
            "counts": counts,
        }
        if not compact:
            del workspace["_next_candidate_id"]
            result["workspace"] = workspace
        return result
