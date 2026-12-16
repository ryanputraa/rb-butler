"""The queue of URLs to visit, kept in SQLite so a crawl can stop and pick up where it left off."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .urls import origin as origin_of

SCHEMA = """
CREATE TABLE IF NOT EXISTS urls (
    url        TEXT PRIMARY KEY,
    origin     TEXT NOT NULL,
    depth      INTEGER NOT NULL,
    priority   INTEGER NOT NULL DEFAULT 0,
    state      TEXT NOT NULL DEFAULT 'pending',
    attempts   INTEGER NOT NULL DEFAULT 0,
    not_before REAL NOT NULL DEFAULT 0,
    parent     TEXT,
    status     INTEGER,
    note       TEXT,
    seq        INTEGER NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS urls_pending ON urls (state, priority DESC, depth, seq);
"""

STATES = ("pending", "in_progress", "done", "failed", "skipped")


@dataclass(frozen=True)
class Entry:
    url: str
    depth: int
    priority: int
    attempts: int
    parent: str | None


class Frontier:
    """URL queue with de-duplication, priorities and retries.

    Order: higher ``priority`` first, then shallower ``depth``, then first-come.
    """

    def __init__(self, path: str | Path = ":memory:", *, clock: Callable[[], float] = time.time):
        self.clock = clock
        self.db = sqlite3.connect(str(path), isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        (seq,) = self.db.execute("SELECT COALESCE(MAX(seq), 0) FROM urls").fetchone()
        self._seq = seq

    def close(self) -> None:
        self.db.close()

    def resume(self) -> int:
        """Put URLs left in progress by a crash or Ctrl-C back in the queue. Returns how many."""
        cur = self.db.execute("UPDATE urls SET state = 'pending' WHERE state = 'in_progress'")
        return cur.rowcount

    def add(self, url: str, depth: int = 0, *, priority: int = 0, parent: str | None = None) -> bool:
        """Queue ``url`` (already normalised). False when it was seen before."""
        self._seq += 1
        cur = self.db.execute(
            "INSERT OR IGNORE INTO urls (url, origin, depth, priority, parent, seq, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (url, origin_of(url), depth, priority, parent, self._seq, self.clock()),
        )
        return cur.rowcount == 1

    def add_many(self, urls: Iterable[str], depth: int, *, priority: int = 0, parent: str | None = None) -> int:
        with self.db:
            return sum(self.add(u, depth, priority=priority, parent=parent) for u in urls)

    def seen(self, url: str) -> bool:
        return self.db.execute("SELECT 1 FROM urls WHERE url = ?", (url,)).fetchone() is not None

    def claim(self, exclude_origins: Iterable[str] = ()) -> Entry | None:
        """Take the next ready URL whose origin isn't in ``exclude_origins`` and mark it in progress."""
        excluded = list(exclude_origins)
        marks = ",".join("?" * len(excluded))
        where = "state = 'pending' AND not_before <= ?" + (f" AND origin NOT IN ({marks})" if excluded else "")
        row = self.db.execute(
            f"SELECT url, depth, priority, attempts, parent FROM urls WHERE {where}"
            " ORDER BY priority DESC, depth, seq LIMIT 1",
            (self.clock(), *excluded),
        ).fetchone()
        if row is None:
            return None
        self.db.execute(
            "UPDATE urls SET state = 'in_progress', attempts = attempts + 1, updated_at = ? WHERE url = ?",
            (self.clock(), row[0]),
        )
        return Entry(row[0], row[1], row[2], row[3] + 1, row[4])

    def _finish(self, url: str, state: str, status: int | None, note: str | None) -> None:
        self.db.execute(
            "UPDATE urls SET state = ?, status = ?, note = ?, updated_at = ? WHERE url = ?",
            (state, status, note, self.clock(), url),
        )

    def done(self, url: str, status: int | None = None, note: str | None = None) -> None:
        self._finish(url, "done", status, note)

    def skip(self, url: str, note: str) -> None:
        self._finish(url, "skipped", None, note)

    def retry_later(self, url: str, at: float, note: str, status: int | None = None) -> None:
        self.db.execute(
            "UPDATE urls SET state = 'pending', not_before = ?, status = ?, note = ?, updated_at = ? WHERE url = ?",
            (at, status, note, self.clock(), url),
        )

    def fail(self, url: str, note: str, status: int | None = None) -> None:
        self._finish(url, "failed", status, note)

    def pending(self) -> int:
        count: int = self.db.execute("SELECT COUNT(*) FROM urls WHERE state = 'pending'").fetchone()[0]
        return count

    def next_ready_at(self) -> float | None:
        """When the earliest waiting retry becomes ready, or None if nothing is pending."""
        at: float | None = self.db.execute("SELECT MIN(not_before) FROM urls WHERE state = 'pending'").fetchone()[0]
        return at

    def stats(self) -> dict[str, int]:
        counts = dict.fromkeys(STATES, 0)
        counts.update(self.db.execute("SELECT state, COUNT(*) FROM urls GROUP BY state").fetchall())
        return counts

    def rows(self, state: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT url, depth, state, attempts, status, note, parent FROM urls"
        args: tuple[str, ...] = ()
        if state:
            sql += " WHERE state = ?"
            args = (state,)
        cols = ("url", "depth", "state", "attempts", "status", "note", "parent")
        return [dict(zip(cols, r, strict=True)) for r in self.db.execute(sql + " ORDER BY seq", args)]
