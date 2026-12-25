"""SQLite record of every added-date write.

The old date and lock are saved before Plex is asked to change anything, so an
interrupted batch can resume and a finished one can be undone.
"""

import os
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Iterable, Mapping, Optional

from plex_api import AddedDate

DATABASE_NAME = "changes.sqlite3"
LOCK_TIMEOUT_SECONDS = 10
RECENT_LIMIT = 10

SCHEMA = """
CREATE TABLE IF NOT EXISTS batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at INTEGER NOT NULL,
    server_id TEXT NOT NULL,
    section_id TEXT NOT NULL,
    type_id TEXT NOT NULL,
    label TEXT NOT NULL,
    max_per_min INTEGER NOT NULL DEFAULT 0,
    undo_of INTEGER REFERENCES batches (id),
    closed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS changes (
    batch_id INTEGER NOT NULL REFERENCES batches (id),
    rating_key TEXT NOT NULL,
    title TEXT,
    expected_added_at INTEGER,
    old_added_at INTEGER,
    old_locked INTEGER,
    new_added_at INTEGER NOT NULL,
    new_locked INTEGER NOT NULL,
    state TEXT NOT NULL,
    note TEXT,
    PRIMARY KEY (batch_id, rating_key)
);
"""


class ChangeState(StrEnum):
    """Where one item is in its batch.

    RECORDED means the old date is saved and the write was sent, but no answer
    confirmed it. Resuming sends it again. Undo checks Plex before touching it.
    """

    QUEUED = "queued"
    RECORDED = "recorded"
    SKIPPED = "skipped"
    WRITTEN = "written"


@dataclass(frozen=True)
class Target:
    """The date and lock one item should end up with."""

    rating_key: str
    added_at: int
    locked: bool
    # When set, the item is skipped unless Plex still holds this date.
    expected_added_at: Optional[int] = None


@dataclass(frozen=True)
class Change:
    target: Target
    state: ChangeState


@dataclass(frozen=True)
class Batch:
    id: int
    created_at: int
    section_id: str
    type_id: str
    label: str
    max_per_min: int
    undo_of: Optional[int]
    closed: bool
    undone: bool
    total: int
    recorded: int
    skipped: int
    written: int

    @property
    def finished_items(self) -> int:
        return self.skipped + self.written

    @property
    def can_undo(self) -> bool:
        return self.closed and not self.undone and self.written + self.recorded > 0


def default_data_dir() -> Path:
    configured = os.environ.get("PLEX_DATA_DIR", "").strip()
    return Path(configured) if configured else Path(__file__).parent.parent / "data"


class ChangeLog:
    def __init__(self, data_dir: Optional[Path] = None):
        directory = data_dir or default_data_dir()
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / DATABASE_NAME
        with closing(self._connect()) as db, db:
            db.executescript(SCHEMA)
            # Creating tables that exist writes nothing. Take the write lock so a
            # read-only log is found here and not halfway through a batch.
            db.execute("BEGIN IMMEDIATE")

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=LOCK_TIMEOUT_SECONDS)
        db.row_factory = sqlite3.Row
        return db

    def create_batch(
        self,
        *,
        server_id: str,
        section_id: str,
        type_id: str,
        label: str,
        targets: Iterable[Target],
        max_per_min: int = 0,
        undo_of: Optional[int] = None,
    ) -> int:
        with closing(self._connect()) as db, db:
            batch_id = db.execute(
                "INSERT INTO batches"
                " (created_at, server_id, section_id, type_id, label,"
                " max_per_min, undo_of)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    int(time.time()),
                    server_id,
                    section_id,
                    type_id,
                    label,
                    max_per_min,
                    undo_of,
                ),
            ).lastrowid
            db.executemany(
                "INSERT INTO changes"
                " (batch_id, rating_key, expected_added_at, new_added_at,"
                " new_locked, state)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (
                        batch_id,
                        target.rating_key,
                        target.expected_added_at,
                        target.added_at,
                        int(target.locked),
                        ChangeState.QUEUED,
                    )
                    for target in targets
                ],
            )
        return batch_id

    def get_batch(self, batch_id: int) -> Batch:
        return self._batches("b.id = ?", (batch_id,))[0]

    def recent(self, server_id: str) -> list[Batch]:
        """Return the latest closed batches that changed something."""
        return self._batches(
            "b.server_id = ? AND b.closed = 1 AND EXISTS ("
            "SELECT 1 FROM changes WHERE batch_id = b.id AND state IN (?, ?))",
            (server_id, ChangeState.RECORDED, ChangeState.WRITTEN),
        )[:RECENT_LIMIT]

    def unfinished(self, server_id: str) -> list[Batch]:
        return self._batches("b.server_id = ? AND b.closed = 0", (server_id,))

    def _batches(self, where: str, values: tuple) -> list[Batch]:
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT b.*, COUNT(c.rating_key) AS total,"
                f" TOTAL(c.state = '{ChangeState.RECORDED}') AS recorded,"
                f" TOTAL(c.state = '{ChangeState.SKIPPED}') AS skipped,"
                f" TOTAL(c.state = '{ChangeState.WRITTEN}') AS written,"
                # Undone once an undo wrote something and left nothing unsent.
                " EXISTS (SELECT 1 FROM batches u JOIN changes uc"
                " ON uc.batch_id = u.id WHERE u.undo_of = b.id GROUP BY u.id"
                f" HAVING TOTAL(uc.state = '{ChangeState.WRITTEN}') > 0"
                f" AND TOTAL(uc.state IN ('{ChangeState.QUEUED}',"
                f" '{ChangeState.RECORDED}')) = 0) AS undone"
                " FROM batches b LEFT JOIN changes c ON c.batch_id = b.id"
                f" WHERE {where} GROUP BY b.id ORDER BY b.id DESC",
                values,
            ).fetchall()
        return [
            Batch(
                id=row["id"],
                created_at=row["created_at"],
                section_id=row["section_id"],
                type_id=row["type_id"],
                label=row["label"],
                max_per_min=row["max_per_min"],
                undo_of=row["undo_of"],
                closed=bool(row["closed"]),
                undone=bool(row["undone"]),
                total=row["total"],
                recorded=int(row["recorded"]),
                skipped=int(row["skipped"]),
                written=int(row["written"]),
            )
            for row in rows
        ]

    def next_changes(self, batch_id: int, limit: int) -> list[Change]:
        """Return up to limit unfinished items that share one date and lock."""
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT * FROM changes WHERE batch_id = ? AND state IN (?, ?)"
                " ORDER BY rowid",
                (batch_id, ChangeState.QUEUED, ChangeState.RECORDED),
            ).fetchall()
        changes = [
            Change(
                target=Target(
                    rating_key=row["rating_key"],
                    added_at=row["new_added_at"],
                    locked=bool(row["new_locked"]),
                    expected_added_at=row["expected_added_at"],
                ),
                state=ChangeState(row["state"]),
            )
            for row in rows
        ]
        if not changes:
            return []
        first = changes[0].target
        return [
            change
            for change in changes
            if (change.target.added_at, change.target.locked)
            == (first.added_at, first.locked)
        ][:limit]

    def record(self, batch_id: int, current: Mapping[str, AddedDate]) -> None:
        """Save old values. An item recorded earlier keeps its first old value."""
        with closing(self._connect()) as db, db:
            db.executemany(
                "UPDATE changes SET title = ?, old_added_at = ?, old_locked = ?,"
                " state = ? WHERE batch_id = ? AND rating_key = ? AND state = ?",
                [
                    (
                        item.title,
                        item.added_at,
                        int(item.locked),
                        ChangeState.RECORDED,
                        batch_id,
                        rating_key,
                        ChangeState.QUEUED,
                    )
                    for rating_key, item in current.items()
                ],
            )

    def mark(
        self,
        batch_id: int,
        rating_keys: Iterable[str],
        state: ChangeState,
        note: Optional[str] = None,
    ) -> None:
        with closing(self._connect()) as db, db:
            db.executemany(
                "UPDATE changes SET state = ?, note = ?"
                " WHERE batch_id = ? AND rating_key = ?",
                [(state, note, batch_id, rating_key) for rating_key in rating_keys],
            )

    def close(self, batch_id: int) -> None:
        """End a batch. Items that were never sent are left alone."""
        with closing(self._connect()) as db, db:
            db.execute("UPDATE batches SET closed = 1 WHERE id = ?", (batch_id,))

    def skip_notes(self, batch_id: int) -> dict[str, int]:
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT note, COUNT(*) AS items FROM changes"
                " WHERE batch_id = ? AND state = ? GROUP BY note ORDER BY note",
                (batch_id, ChangeState.SKIPPED),
            ).fetchall()
        return {row["note"]: row["items"] for row in rows}

    def undo_targets(self, batch_id: int) -> list[Target]:
        """Return the old dates, each tied to the date this app wrote over it."""
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT * FROM changes WHERE batch_id = ? AND state IN (?, ?)"
                " AND old_added_at IS NOT NULL ORDER BY rowid",
                (batch_id, ChangeState.RECORDED, ChangeState.WRITTEN),
            ).fetchall()
        return [
            Target(
                rating_key=row["rating_key"],
                added_at=row["old_added_at"],
                locked=bool(row["old_locked"]),
                expected_added_at=row["new_added_at"],
            )
            for row in rows
        ]
