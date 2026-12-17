"""The queue of URLs to visit, kept in SQLite so a crawl can stop and pick up where it left off."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Any

from .urls import host_of
from .urls import origin as origin_of

SCHEMA = """
CREATE TABLE IF NOT EXISTS urls (
    url        TEXT PRIMARY KEY,
    origin     TEXT NOT NULL,
    host       TEXT NOT NULL DEFAULT '',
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

# Created after _migrate() has made sure the host column exists.
INDEXES = """
CREATE INDEX IF NOT EXISTS urls_host ON urls (state, host, not_before);
CREATE INDEX IF NOT EXISTS urls_ready ON urls (state, not_before);
"""

# Beyond this many busy hosts, filter in Python rather than bind one SQL parameter per host.
MAX_BOUND_HOSTS = 500

STATES = ("pending", "in_progress", "done", "failed", "skipped")
COLUMNS = ("url", "depth", "state", "attempts", "status", "note", "parent", "updated_at")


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

    One crawler should use a state file at a time: :meth:`resume` hands back everything another
    process has in progress. Reading it from elsewhere while a crawl runs (``rows()``, ``stats()``,
    the ``sqlite3`` shell) is fine.
    """

    def __init__(self, path: str | Path = ":memory:", *, clock: Callable[[], float] = time.time):
        self.clock = clock
        self._depth = 0  # nesting of transaction()
        self.db = sqlite3.connect(str(path), isolation_level=None, timeout=30)
        self.db.execute("PRAGMA journal_mode=WAL")
        # In WAL mode NORMAL can lose the last few commits on power loss but never corrupts the
        # file, and it doesn't wait for the disk on every queued link.
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)
        self._migrate()
        self.db.executescript(INDEXES)
        (seq,) = self.db.execute("SELECT COALESCE(MAX(seq), 0) FROM urls").fetchone()
        self._seq: int = seq

    def _migrate(self) -> None:
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(urls)")}
        if "host" not in columns:  # state files from before pacing was per host
            with self.transaction():
                self.db.execute("ALTER TABLE urls ADD COLUMN host TEXT NOT NULL DEFAULT ''")
                rows = self.db.execute("SELECT url FROM urls").fetchall()
                self.db.executemany("UPDATE urls SET host = ? WHERE url = ?", [(host_of(u), u) for (u,) in rows])

    def close(self) -> None:
        self.db.close()

    def __enter__(self) -> Frontier:
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Group writes into one commit (they nest; the outermost one commits)."""
        if self._depth:
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
            return
        self.db.execute("BEGIN IMMEDIATE")
        self._depth = 1
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        else:
            self.db.execute("COMMIT")
        finally:
            self._depth = 0

    def resume(self) -> int:
        """Put URLs left in progress by a crash or Ctrl-C back in the queue. Returns how many."""
        cur = self.db.execute("UPDATE urls SET state = 'pending' WHERE state = 'in_progress'")
        return cur.rowcount

    def add(self, url: str, depth: int = 0, *, priority: int = 0, parent: str | None = None) -> bool:
        """Queue ``url`` (already normalised). False when it was seen before."""
        self._seq += 1
        cur = self.db.execute(
            "INSERT OR IGNORE INTO urls (url, origin, host, depth, priority, parent, seq, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (url, origin_of(url), host_of(url), depth, priority, parent, self._seq, self.clock()),
        )
        return cur.rowcount == 1

    def add_many(self, urls: Iterable[str], depth: int, *, priority: int = 0, parent: str | None = None) -> int:
        with self.transaction():
            return sum(self.add(u, depth, priority=priority, parent=parent) for u in urls)

    def seed_hosts(self) -> set[str]:
        """Hosts of the URLs queued at depth 0: the seeds of every run, and where they redirected."""
        return {host for (host,) in self.db.execute("SELECT DISTINCT host FROM urls WHERE depth = 0")}

    def seen(self, url: str) -> bool:
        return self.db.execute("SELECT 1 FROM urls WHERE url = ?", (url,)).fetchone() is not None

    def claim(self, exclude_hosts: Iterable[str] = ()) -> Entry | None:
        """Take the next ready URL whose host isn't in ``exclude_hosts`` and mark it in progress."""
        excluded = set(exclude_hosts)
        now = self.clock()
        order = " ORDER BY priority DESC, depth, seq"
        columns = "SELECT url, depth, priority, attempts, parent, host FROM urls"
        with self.transaction():
            row: tuple[Any, ...] | None
            if not excluded:
                row = self.db.execute(
                    f"{columns} WHERE state = 'pending' AND not_before <= ?{order} LIMIT 1", (now,)
                ).fetchone()
            elif not self._ready_elsewhere(excluded, now):
                # The common idle case (one site, its slot busy): skip the scan over all its URLs.
                return None
            elif len(excluded) <= MAX_BOUND_HOSTS:
                marks = ",".join("?" * len(excluded))
                row = self.db.execute(
                    f"{columns} WHERE state = 'pending' AND not_before <= ? AND host NOT IN ({marks}){order} LIMIT 1",
                    (now, *excluded),
                ).fetchone()
            else:
                rows = self.db.execute(f"{columns} WHERE state = 'pending' AND not_before <= ?{order}", (now,))
                row = next((r for r in rows if r[5] not in excluded), None)
            if row is None:
                return None
            self.db.execute(
                "UPDATE urls SET state = 'in_progress', attempts = attempts + 1, updated_at = ? WHERE url = ?",
                (now, row[0]),
            )
        return Entry(row[0], row[1], row[2], row[3] + 1, row[4])

    def _ready_elsewhere(self, excluded: set[str], now: float) -> bool:
        """Whether some host outside ``excluded`` has a ready URL, by stepping through the hosts
        with pending URLs on the index rather than reading every pending row."""
        row = self.db.execute("SELECT MIN(host) FROM urls WHERE state = 'pending'").fetchone()
        while row is not None and row[0] is not None:
            host: str = row[0]
            if (
                host not in excluded
                and self.db.execute(
                    "SELECT 1 FROM urls WHERE state = 'pending' AND host = ? AND not_before <= ? LIMIT 1", (host, now)
                ).fetchone()
            ):
                return True
            row = self.db.execute(
                "SELECT host FROM urls WHERE state = 'pending' AND host > ? ORDER BY host LIMIT 1", (host,)
            ).fetchone()
        return False

    def release(self, url: str) -> None:
        """Hand back a claimed URL that was never requested, without counting the attempt."""
        self.db.execute(
            "UPDATE urls SET state = 'pending', attempts = MAX(attempts - 1, 0), updated_at = ?"
            " WHERE url = ? AND state = 'in_progress'",
            (self.clock(), url),
        )

    def _finish(self, url: str, state: str, status: int | None, note: str | None) -> None:
        self.db.execute(
            "UPDATE urls SET state = ?, status = ?, note = ?, updated_at = ? WHERE url = ?",
            (state, status, note, self.clock(), url),
        )

    def done(self, url: str, status: int | None = None, note: str | None = None) -> None:
        self._finish(url, "done", status, note)

    def skip(self, url: str, note: str) -> None:
        """Record that ``url`` won't be requested (robots.txt said no), so no attempt counts."""
        self.db.execute(
            "UPDATE urls SET state = 'skipped', status = NULL, note = ?, updated_at = ?,"
            " attempts = CASE WHEN state = 'in_progress' THEN MAX(attempts - 1, 0) ELSE attempts END"
            " WHERE url = ?",
            (note, self.clock(), url),
        )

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
        row = self.db.execute(
            "SELECT not_before FROM urls WHERE state = 'pending' ORDER BY not_before LIMIT 1"
        ).fetchone()
        return None if row is None else float(row[0])

    def stats(self) -> dict[str, int]:
        counts = dict.fromkeys(STATES, 0)
        counts.update(self.db.execute("SELECT state, COUNT(*) FROM urls GROUP BY state").fetchall())
        return counts

    def iter_rows(self, state: str | None = None) -> Iterator[dict[str, Any]]:
        """Every URL in the order it was queued, as a dict of :data:`COLUMNS`."""
        sql = f"SELECT {', '.join(COLUMNS)} FROM urls"
        args: tuple[str, ...] = ()
        if state:
            sql += " WHERE state = ?"
            args = (state,)
        for row in self.db.execute(sql + " ORDER BY seq", args):
            yield dict(zip(COLUMNS, row, strict=True))

    def rows(self, state: str | None = None) -> list[dict[str, Any]]:
        return list(self.iter_rows(state))
