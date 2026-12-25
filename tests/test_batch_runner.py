import threading

import pytest
import requests

from batch_runner import NOTE_CHANGED, NOTE_MISSING, NOTE_OTHER_LIBRARY
from change_log import ChangeLog, Target
from fake_plex import MOVIE, MOVIES_SECTION
from plex_api import MAX_IDS_PER_WRITE

NEW_DATE = 1_420_099_200


def movie_targets(server, count=55):
    keys = [k for k, i in server.items.items() if i["section"] == MOVIES_SECTION]
    return [Target(key, NEW_DATE, True) for key in keys[:count]]


def start(runner, targets):
    return runner.start(MOVIES_SECTION, MOVIE, "Movies", targets)


def test_batch_writes_every_item_in_few_requests(server, runner):
    batch = runner.run(start(runner, movie_targets(server)))
    assert (batch.written, batch.total, batch.closed) == (55, 55, True)
    assert [len(w.query["id"].split(",")) for w in server.writes] == [
        MAX_IDS_PER_WRITE,
        55 - MAX_IDS_PER_WRITE,
    ]


def test_undo_restores_exact_dates_and_locks(server, runner):
    server.items["100"]["locked"] = True
    before = server.dates()
    batch = runner.run(start(runner, movie_targets(server)))
    assert server.dates() != before

    undo = runner.run(runner.start_undo(batch.id))
    assert undo.written == 55
    assert server.dates() == before
    assert not runner.log.get_batch(batch.id).can_undo


def test_an_undo_can_be_undone(server, runner):
    batch = runner.run(start(runner, movie_targets(server, 3)))
    after = server.dates()
    undo = runner.run(runner.start_undo(batch.id))
    runner.run(runner.start_undo(undo.id))
    assert server.dates() == after


def test_undo_leaves_items_that_changed_since(server, runner):
    batch = runner.run(start(runner, movie_targets(server, 3)))
    server.items["101"]["addedAt"] = 7
    undo = runner.run(runner.start_undo(batch.id))
    assert (undo.written, undo.skipped) == (2, 1)
    assert runner.log.skip_notes(undo.id) == {NOTE_CHANGED: 1}
    assert server.items["101"]["addedAt"] == 7


def test_old_dates_are_on_disk_before_the_write(server, runner, monkeypatch):
    old = server.items["100"]["addedAt"]
    seen = []

    def check_log(*args, **kwargs):
        seen.extend(ChangeLog().undo_targets(batch_id))

    monkeypatch.setattr(runner.plex, "update_added_dates", check_log)
    batch_id = start(runner, movie_targets(server, 1))
    runner.run(batch_id)
    assert [target.added_at for target in seen] == [old]


def test_interrupted_batch_resumes_without_losing_old_dates(server, runner):
    before = server.dates()
    batch_id = start(runner, movie_targets(server))
    assert not runner.step(batch_id, limit=8).closed
    assert len(server.written_ids()) == 8

    batch = runner.run(batch_id)
    assert batch.written == 55
    assert len(server.written_ids()) == len(set(server.written_ids())) == 55
    runner.run(runner.start_undo(batch_id))
    assert server.dates() == before


def test_write_with_a_lost_answer_keeps_the_first_old_date(server, runner, monkeypatch):
    before = server.dates()
    send = runner.plex.update_added_dates

    def lose_answer(*args, **kwargs):
        send(*args, **kwargs)
        raise requests.ConnectionError("answer lost")

    batch_id = start(runner, movie_targets(server, 3))
    with monkeypatch.context() as patch:
        patch.setattr(runner.plex, "update_added_dates", lose_answer)
        with pytest.raises(requests.ConnectionError):
            runner.step(batch_id)
    assert runner.log.get_batch(batch_id).recorded == 3

    assert runner.run(batch_id).written == 3
    runner.run(runner.start_undo(batch_id))
    assert server.dates() == before


def test_refused_token_stops_the_batch_at_once(server, runner):
    server.failures["PUT"] = 401
    batch_id = start(runner, movie_targets(server))
    with pytest.raises(requests.HTTPError):
        runner.run(batch_id)
    assert len(server.writes) == 1
    batch = runner.log.get_batch(batch_id)
    assert (batch.written, batch.recorded, batch.closed) == (0, 0, False)

    server.failures.clear()
    assert runner.run(batch_id).written == 55


def test_items_from_another_library_or_gone_are_skipped(server, runner):
    before = server.dates()
    targets = [Target(key, NEW_DATE, True) for key in ("100", "300", "999")]
    batch = runner.run(start(runner, targets))
    assert (batch.written, batch.skipped) == (1, 2)
    assert runner.log.skip_notes(batch.id) == {NOTE_MISSING: 1, NOTE_OTHER_LIBRARY: 1}
    assert server.written_ids() == ["100"]
    assert server.dates()["300"] == before["300"]


def test_overlapping_runs_do_not_miscount(server, runner, monkeypatch):
    before = server.dates()
    batch = runner.run(start(runner, movie_targets(server, 3)))
    undo_id = runner.start_undo(batch.id)
    both_reading = threading.Barrier(2)
    written = threading.Event()
    read, send = runner.plex.get_added_dates, runner.plex.update_added_dates

    def read_together(item_ids):
        # If steps can overlap, one of them reads Plex after the other wrote.
        try:
            waits = both_reading.wait(timeout=0.5) == 1
        except threading.BrokenBarrierError:
            waits = False
        if waits:
            written.wait(timeout=5)
        return read(item_ids)

    def send_and_tell(*args, **kwargs):
        send(*args, **kwargs)
        written.set()

    monkeypatch.setattr(runner.plex, "get_added_dates", read_together)
    monkeypatch.setattr(runner.plex, "update_added_dates", send_and_tell)
    threads = [threading.Thread(target=runner.run, args=(undo_id,)) for _ in "ab"]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    undo = runner.log.get_batch(undo_id)
    assert (undo.written, undo.skipped) == (3, 0)
    assert server.dates() == before


def test_batches_belong_to_one_server(server, runner):
    runner.run(start(runner, movie_targets(server, 1)))
    unfinished = start(runner, movie_targets(server, 1))
    assert [b.id for b in runner.log.unfinished(runner.server_id)] == [unfinished]
    assert len(runner.log.recent(runner.server_id)) == 1
    assert runner.log.unfinished("other") == runner.log.recent("other") == []
