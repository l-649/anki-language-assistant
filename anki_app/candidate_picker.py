"""Short-lived, paginated indexes for the library's marked vocabulary picker."""

from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
import sqlite3
from threading import Lock
from time import monotonic
from uuid import uuid4

from .languages import Language
from .markdown_source import iter_candidates


PAGE_SIZE = 30
SESSION_LIFETIME = 30 * 60
MAX_SESSIONS = 8


@dataclass
class _Picker:
    database: sqlite3.Connection
    source_name: str
    language: Language
    total: int
    touched: float


class CandidatePickers:
    def __init__(self) -> None:
        self._sessions: OrderedDict[str, _Picker] = OrderedDict()
        self._lock = Lock()

    def open(self, source: str, source_name: str, language: Language) -> str:
        # SQLite unlinks this private temporary database when the connection closes.
        database = sqlite3.connect("", check_same_thread=False)
        database.row_factory = sqlite3.Row
        try:
            database.execute("PRAGMA cache_size = -512")
            database.execute("""
                CREATE TABLE marks (
                    id INTEGER PRIMARY KEY, term TEXT, example TEXT,
                    context TEXT, line INTEGER, searchable TEXT
                )
            """)
            insert = database.executemany("INSERT INTO marks VALUES (?, ?, ?, ?, ?, ?)", (
                (item.id, item.term, item.example, item.context, item.line, f"{item.term} {item.example}".lower())
                for item in iter_candidates(source, language, limit=None)
            ))
            database.commit()
        except BaseException:
            database.close()
            raise
        identifier = uuid4().hex
        with self._lock:
            self._expire()
            if len(self._sessions) >= MAX_SESSIONS:
                self._sessions.popitem(last=False)[1].database.close()
            self._sessions[identifier] = _Picker(database, source_name, language, insert.rowcount, monotonic())
        return identifier

    def _expire(self) -> None:
        cutoff = monotonic() - SESSION_LIFETIME
        while self._sessions and next(iter(self._sessions.values())).touched <= cutoff:
            self._sessions.popitem(last=False)[1].database.close()

    @contextmanager
    def _use(self, identifier: str):
        with self._lock:
            self._expire()
            session = self._sessions[identifier]
            session.touched = monotonic()
            self._sessions.move_to_end(identifier)
            yield session

    def page(self, identifier: str, page: int, query: str) -> dict:
        with self._use(identifier) as session:
            query = query.strip().lower()
            where = "WHERE instr(searchable, ?) > 0" if query else ""
            params = (query,) if query else ()
            filtered = session.total
            if query:
                filtered = session.database.execute(f"SELECT count(*) FROM marks {where}", params).fetchone()[0]
            pages = max(1, (filtered + PAGE_SIZE - 1) // PAGE_SIZE)
            page = min(page, pages)
            rows = session.database.execute(
                f"SELECT id, term, example, line FROM marks {where} ORDER BY id LIMIT ? OFFSET ?",
                (*params, PAGE_SIZE, (page - 1) * PAGE_SIZE),
            )
            return {
                "id": identifier, "page": page, "pages": pages,
                "total": session.total, "filtered": filtered,
                "candidates": [dict(row) for row in rows],
            }

    def select(self, identifier: str, ids: list[int]) -> tuple[str, Language, list[dict]]:
        with self._use(identifier) as session:
            picked = []
            ids = sorted(set(ids))
            for start in range(0, len(ids), 500):
                batch = ids[start:start + 500]
                placeholders = ", ".join("?" for _ in batch)
                rows = session.database.execute(
                    f"SELECT id, term, example, context, line FROM marks WHERE id IN ({placeholders}) ORDER BY id",
                    batch,
                )
                picked.extend(dict(row) for row in rows)
            if len(picked) != len(ids):
                raise ValueError("所选标词已变化，请重新选择。")
            return session.source_name, session.language, picked

    def close(self, identifier: str) -> None:
        with self._lock:
            session = self._sessions.pop(identifier, None)
            if session:
                session.database.close()

    def clear(self) -> None:
        with self._lock:
            for session in self._sessions.values():
                session.database.close()
            self._sessions.clear()
