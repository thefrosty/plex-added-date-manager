"""Applies batches of added-date changes in small, resumable steps."""

import threading
from typing import Iterable, Optional

import requests

from change_log import Batch, Change, ChangeLog, ChangeState, Target
from plex_api import MAX_IDS_PER_WRITE, AddedDate, PlexAPI

NOTE_CHANGED = "the date was changed again since"
NOTE_MISSING = "no longer in Plex"
NOTE_OTHER_LIBRARY = "in another library"

# A click starts a new Streamlit run while the old one may still be mid-request,
# and two tabs can resume the same batch. Steps never overlap.
_step_lock = threading.Lock()


class BatchRunner:
    def __init__(self, plex: PlexAPI, log: ChangeLog, server_id: str):
        self.plex = plex
        self.log = log
        self.server_id = server_id

    def start(
        self,
        section_id: str,
        type_id: str,
        label: str,
        targets: Iterable[Target],
        max_per_min: int = 0,
    ) -> int:
        """Save a batch. Nothing is sent to Plex until step() or run()."""
        return self.log.create_batch(
            server_id=self.server_id,
            section_id=section_id,
            type_id=type_id,
            label=label,
            targets=targets,
            max_per_min=max_per_min,
        )

    def start_undo(self, batch_id: int) -> int:
        batch = self.log.get_batch(batch_id)
        return self.log.create_batch(
            server_id=self.server_id,
            section_id=batch.section_id,
            type_id=batch.type_id,
            label=f"Undo of #{batch.id} ({batch.label})",
            targets=self.log.undo_targets(batch_id),
            max_per_min=batch.max_per_min,
            undo_of=batch_id,
        )

    def step(self, batch_id: int, limit: int = MAX_IDS_PER_WRITE) -> Batch:
        """Write the next group of items and return the batch's new state.

        Old values are committed to the log before the write goes out. A request
        that fails raises, and leaves the batch ready to resume.
        """
        with _step_lock:
            batch = self.log.get_batch(batch_id)
            if batch.closed:
                return batch
            changes = self.log.next_changes(batch_id, limit)
            if changes:
                self._write(batch, changes)
            if not self.log.next_changes(batch_id, 1):
                self.log.close(batch_id)
            return self.log.get_batch(batch_id)

    def run(self, batch_id: int) -> Batch:
        batch = self.step(batch_id)
        while not batch.closed:
            batch = self.step(batch_id)
        return batch

    def unfinished(self) -> list[Batch]:
        """Return open batches, counted after any request that is in flight."""
        with _step_lock:
            return self.log.unfinished(self.server_id)

    def _write(self, batch: Batch, changes: list[Change]) -> None:
        current = self.plex.get_added_dates(
            change.target.rating_key for change in changes
        )
        writable: dict[str, AddedDate] = {}
        for change in changes:
            rating_key = change.target.rating_key
            item = current.get(rating_key)
            note = self._skip_note(batch, change, item)
            if note:
                self.log.mark(batch.id, [rating_key], ChangeState.SKIPPED, note)
            else:
                writable[rating_key] = item
        if not writable:
            return

        self.log.record(batch.id, writable)
        target = changes[0].target
        try:
            self.plex.update_added_dates(
                batch.section_id,
                writable,
                batch.type_id,
                target.added_at,
                lock=target.locked,
            )
        except requests.HTTPError as error:
            if error.response is not None and error.response.status_code < 500:
                # Plex refused the request, so these items are unchanged.
                self.log.mark(batch.id, writable, ChangeState.QUEUED)
            raise
        self.log.mark(batch.id, writable, ChangeState.WRITTEN)

    @staticmethod
    def _skip_note(
        batch: Batch, change: Change, item: Optional[AddedDate]
    ) -> Optional[str]:
        if item is None:
            return NOTE_MISSING
        if item.section_id not in (None, batch.section_id):
            return NOTE_OTHER_LIBRARY
        expected = change.target.expected_added_at
        if (
            change.state is ChangeState.QUEUED
            and expected is not None
            and item.added_at != expected
        ):
            return NOTE_CHANGED
        return None
