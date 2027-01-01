"""Local SQLite storage for saved reading materials."""

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, get_args
from uuid import uuid4

from .languages import Language


DocumentSource = Literal["translation", "image", "paste"]


class LibraryUnavailable(Exception):
    """Raised when the local subtitle database cannot be accessed."""


class LibraryConflict(Exception):
    """The document changed since it was opened."""


@dataclass(frozen=True)
class ReadingEdit:
    """Replace a range of Unicode code points in a specific saved revision."""

    start: int
    end: int
    text: str

    def apply(self, original: str) -> str:
        if not 0 <= self.start <= self.end <= len(original):
            raise ValueError("文档修改范围无效。")
        return original[:self.start] + self.text + original[self.end:]


class SubtitleLibrary:
    def __init__(self, path: Path) -> None:
        self.path = path

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.path)) as connection, connection:
                connection.row_factory = sqlite3.Row
                connection.execute("""
                    CREATE TABLE IF NOT EXISTS subtitles (
                        id TEXT PRIMARY KEY,
                        title TEXT NOT NULL,
                        source TEXT NOT NULL,
                        url TEXT,
                        saved_at TEXT NOT NULL,
                        reading TEXT NOT NULL,
                        original_reading TEXT NOT NULL,
                        subtitles TEXT NOT NULL,
                        language TEXT NOT NULL DEFAULT 'en'
                    )
                """)
                if "language" not in {row["name"] for row in connection.execute("PRAGMA table_info(subtitles)")}:
                    connection.execute("BEGIN IMMEDIATE")
                    if "language" not in {row["name"] for row in connection.execute("PRAGMA table_info(subtitles)")}:
                        connection.execute("ALTER TABLE subtitles ADD COLUMN language TEXT NOT NULL DEFAULT 'en'")
                    connection.commit()
                yield connection
        except (OSError, sqlite3.Error) as error:
            raise LibraryUnavailable("无法访问本地语料库，请检查磁盘空间和读写权限后重试。") from error

    def list_entries(self, language: str | None = None) -> list[dict]:
        with self._connection() as connection:
            rows = connection.execute("""
                SELECT id, title, source, url, saved_at, language
                FROM subtitles WHERE ? IS NULL OR language = ?
                ORDER BY saved_at DESC, id DESC
            """, (language, language))
            sources = get_args(DocumentSource)
            return [dict(row, is_document=row["source"] in sources) for row in rows]

    def get(self, identifier: str) -> dict:
        with self._connection() as connection:
            row = connection.execute("SELECT * FROM subtitles WHERE id = ?", (identifier,)).fetchone()
            if row is None:
                raise KeyError(identifier)
            entry = dict(row)
            entry["documents"] = {name: entry.pop(name) for name in ("reading", "original_reading", "subtitles")}
            return entry

    def reading_snapshot(self, identifier: str) -> tuple[str, Language, str, str]:
        """Read the current reading without loading the original or subtitle tracks."""
        with self._connection() as connection:
            row = connection.execute(
                "SELECT reading, language, title, saved_at FROM subtitles WHERE id = ?", (identifier,),
            ).fetchone()
            if row is None:
                raise KeyError(identifier)
            return row["reading"], row["language"], row["title"], row["saved_at"]

    def append_document(
        self, language: str, markdown: str, *, source: DocumentSource, identifier: str | None, title: str,
    ) -> dict:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            saved_at = datetime.now(UTC).isoformat(timespec="microseconds")
            if identifier is None:
                identifier = uuid4().hex
                connection.execute("""
                    INSERT INTO subtitles (id, title, source, saved_at, reading, original_reading, subtitles, language)
                    VALUES (?, ?, ?, ?, ?, ?, '', ?)
                """, (identifier, title, source, saved_at, markdown, markdown, language))
            else:
                # Keep the appended passage even when the reader later resets annotations.
                changed = connection.execute("""
                    UPDATE subtitles SET reading = rtrim(reading, char(13) || char(10)) || ?,
                        original_reading = rtrim(original_reading, char(13) || char(10)) || ?, saved_at = ?
                    WHERE id = ? AND language = ?
                """, ("\n\n" + markdown, "\n\n" + markdown, saved_at, identifier, language))
                if not changed.rowcount:
                    raise KeyError(identifier)
            return {"id": identifier, "saved_at": saved_at}

    def save(
        self, identifier: str, reading: str | ReadingEdit, load_job: Callable[[str], dict] | None,
        *, expected_saved_at: str | None = None, previous_submission: str | None = None,
    ) -> dict:
        if isinstance(reading, ReadingEdit) and not expected_saved_at:
            raise ValueError("局部保存需要文档版本。")
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if expected_saved_at is not None:
                row = connection.execute("SELECT saved_at, reading FROM subtitles WHERE id = ?", (identifier,)).fetchone()
                if row is None:
                    raise KeyError(identifier)
                # A closing tab can submit a newer full snapshot while its manual
                # save is still in flight. Never rebase a positional edit.
                follows_submission = isinstance(reading, str) and row["reading"] == previous_submission
                if row["saved_at"] != expected_saved_at and not follows_submission:
                    raise LibraryConflict("文档已在其他页面更新。请先复制当前修改，刷新页面后再编辑。")
                if isinstance(reading, ReadingEdit):
                    reading = reading.apply(row["reading"])
            saved_at = datetime.now(UTC).isoformat(timespec="microseconds")
            changed = connection.execute(
                "UPDATE subtitles SET reading = ?, saved_at = ? WHERE id = ?",
                (reading, saved_at, identifier),
            )
            if not changed.rowcount:
                if load_job is None:
                    raise KeyError(identifier)
                job = load_job(identifier)
                connection.execute("""
                    INSERT INTO subtitles (id, title, source, url, saved_at, reading, original_reading, subtitles, language)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    identifier, job["title"], job["source"], job["url"], saved_at, reading,
                    job["documents"]["reading"], job["documents"]["subtitles"], job.get("language", "en"),
                ))
            return {"id": identifier, "saved_at": saved_at}

    def delete(self, identifier: str) -> None:
        with self._connection() as connection:
            deleted = connection.execute("DELETE FROM subtitles WHERE id = ?", (identifier,))
            if not deleted.rowcount:
                raise KeyError(identifier)
