import pytest
import streamlit as st
from urllib3.util.retry import Retry

from batch_runner import BatchRunner
from change_log import ChangeLog
from fake_plex import FakePlex
from plex_api import PlexAPI


@pytest.fixture(autouse=True)
def no_retry_delay(monkeypatch):
    monkeypatch.setattr(Retry, "get_backoff_time", lambda self: 0)


@pytest.fixture
def server():
    fake = FakePlex()
    yield fake
    fake.close()


@pytest.fixture
def env(server, tmp_path, monkeypatch):
    for name, value in {
        "PLEX_BASE_URL": server.url,
        "PLEX_DATA_DIR": str(tmp_path),
        "PLEX_MOVIE_SECTION_ID": "1",
        "PLEX_MUSIC_SECTION_ID": "9",
        "PLEX_PAGE_SIZE": "20",
        "PLEX_TIMEZONE": "America/Los_Angeles",
        "PLEX_TOKEN": "test-token",
        "PLEX_TV_SECTION_ID": "2",
    }.items():
        monkeypatch.setenv(name, value)
    st.cache_data.clear()
    st.cache_resource.clear()


@pytest.fixture
def plex(env):
    return PlexAPI()


@pytest.fixture
def log(env):
    return ChangeLog()


@pytest.fixture
def runner(plex, log):
    return BatchRunner(plex, log, plex.get_server_id())
