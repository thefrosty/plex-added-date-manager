import pytest
import requests

from fake_plex import MOVIE, MOVIES_SECTION, FakePlex
from plex_api import MAX_IDS_PER_WRITE, MAX_RETRIES


@pytest.mark.parametrize("bad_id", ["", " ", None, "None", "1,", "1/../2", "٣"])
def test_write_refuses_a_malformed_item_id(server, plex, bad_id):
    before = server.dates()
    with pytest.raises(ValueError):
        plex.update_added_dates(MOVIES_SECTION, ["100", bad_id], MOVIE, 1)
    assert server.writes == []
    assert server.dates() == before


def test_write_refuses_an_empty_list(server, plex):
    with pytest.raises(ValueError):
        plex.update_added_dates(MOVIES_SECTION, [], MOVIE, 1)
    assert server.writes == []


def test_write_refuses_more_items_than_one_request_should_carry(server, plex):
    ids = [str(n) for n in range(MAX_IDS_PER_WRITE + 1)]
    with pytest.raises(ValueError):
        plex.update_added_dates(MOVIES_SECTION, ids, MOVIE, 1)
    assert server.writes == []


def test_section_id_cannot_reach_another_plex_address(server, plex):
    with pytest.raises(ValueError):
        plex.fetch_items("1/../../../:/prefs?x=1#", MOVIE)
    with pytest.raises(ValueError):
        plex.update_added_dates("1/refresh", ["100"], MOVIE, 1)
    assert server.requests == []


@pytest.mark.parametrize("lock", [True, False])
def test_write_always_states_the_lock(server, plex, lock):
    server.items["100"]["locked"] = not lock
    plex.update_added_dates(MOVIES_SECTION, ["100"], MOVIE, 5, lock=lock)
    assert server.items["100"]["addedAt"] == 5
    assert server.items["100"]["locked"] is lock


def test_group_is_written_in_one_request(server, plex):
    plex.update_added_dates(MOVIES_SECTION, ["100", "101"], MOVIE, 5)
    assert [w.query["id"] for w in server.writes] == ["100,101"]


def test_server_errors_are_retried_a_fixed_number_of_times(server, plex):
    server.failures["PUT"] = 503
    with pytest.raises(requests.HTTPError):
        plex.update_added_dates(MOVIES_SECTION, ["100"], MOVIE, 5)
    assert len(server.writes) == MAX_RETRIES + 1


def test_refused_token_is_not_retried(server, plex):
    server.failures["PUT"] = 401
    with pytest.raises(requests.HTTPError):
        plex.update_added_dates(MOVIES_SECTION, ["100"], MOVIE, 5)
    assert len(server.writes) == 1


def test_added_dates_include_lock_and_library(server, plex):
    server.items["100"]["locked"] = True
    found = plex.get_added_dates(["100", "300", "999"])
    assert set(found) == {"100", "300"}
    assert found["100"].locked and not found["300"].locked
    assert found["100"].added_at == server.items["100"]["addedAt"]
    assert found["300"].section_id == "3"
    assert plex.get_added_dates(["999"]) == {}


def test_redirect_to_another_host_does_not_get_the_token(server, plex):
    other = FakePlex()
    try:
        server.redirect_to = other.url
        plex.fetch_items(MOVIES_SECTION, MOVIE)
        assert [r.token for r in server.requests] == ["test-token"]
        assert [r.token for r in other.requests] == [None]
    finally:
        other.close()


@pytest.mark.parametrize(
    "path", ["", "https://example.com/a.jpg", "@example.com/a.jpg"]
)
def test_images_are_only_requested_from_the_plex_server(server, plex, path):
    with pytest.raises(ValueError):
        plex.get_image(path)
    assert server.requests == []


def test_token_is_sent_in_a_header_and_never_in_an_address(server, plex):
    path = server.add_poster(100)
    plex.get_image(path)
    plex.fetch_items(MOVIES_SECTION, MOVIE)
    assert {r.token for r in server.requests} == {"test-token"}
    assert not any("test-token" in str(r.query) for r in server.requests)
