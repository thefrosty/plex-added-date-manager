import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

from change_log import ChangeLog, Target
from fake_plex import MOVIE, MOVIES_SECTION

APP = str(Path(__file__).parent.parent / "src" / "app.py")
BATCH_DAY = datetime.date(2015, 1, 1)
ZONE = ZoneInfo("America/Los_Angeles")


@pytest.fixture
def app(env):
    return open_app()


def open_app():
    app = AppTest.from_file(APP, default_timeout=60).run()
    assert not app.exception
    return app


def click(app, key):
    app.button(key=key).click().run()
    assert not app.exception


def ticked(app, prefix="movie"):
    marker = f"{prefix}_sel_"
    return {
        box.key.removeprefix(marker)
        for box in app.checkbox
        if box.key and box.key.startswith(marker) and box.value
    }


def selected(app, prefix="movie"):
    """Return the selection after checking that the page shows the same count."""
    chosen = app.session_state[f"{prefix}_selected"]
    assert f"Selected: {len(chosen)}" in [c.value for c in app.caption]
    return chosen


def texts(elements):
    return [element.value for element in elements]


def has_button(app, key):
    return any(button.key == key for button in app.button)


def sent_to_browser(app):
    """Return everything the page sent to the browser, as text."""

    def walk(block):
        for node in block.children.values():
            yield str(getattr(node, "proto", ""))
            if hasattr(node, "children"):
                yield from walk(node)

    return "\n".join(
        text for root in app._tree.children.values() for text in walk(root)
    )


def apply_batch(app, prefix="movie", day=BATCH_DAY):
    app.date_input(key=f"{prefix}_batch_date").set_value(day).run()
    click(app, f"{prefix}_apply_batch")
    click(app, f"{prefix}_confirm_yes")


def test_clear_all_clears_what_apply_would_write(server, app):
    for key in ("152", "153", "154"):
        app.checkbox(key=f"movie_sel_{key}").check().run()
    assert selected(app) == ticked(app) == {"152", "153", "154"}
    click(app, "movie_clear_all")
    assert selected(app) == ticked(app) == set()
    click(app, "movie_apply_batch")
    assert "No items selected." in texts(app.warning)
    assert server.writes == []


def test_select_page_covers_only_the_visible_page(app):
    click(app, "movie_select_page")
    first_page = set(selected(app))
    assert len(first_page) == 20 and ticked(app) == first_page
    click(app, "movie_top_next")
    assert selected(app) == first_page and ticked(app) == set()
    click(app, "movie_select_page")
    assert len(selected(app)) == 40
    click(app, "movie_clear_page")
    assert selected(app) == first_page and ticked(app) == set()


def test_select_results_updates_every_item_it_reports(server, app):
    click(app, "movie_select_all_results")
    assert "Selected 55 items matching the filters." in texts(app.success)
    assert len(selected(app)) == 55 and len(ticked(app)) == 20
    apply_batch(app)
    assert "Updated 55 of 55 items." in texts(app.success)
    assert len(set(server.written_ids())) == 55
    assert selected(app) == set()


def test_title_filter_selects_the_albums_it_shows(app):
    app.session_state["active_library_tab"] = "Music"
    app.run()
    app.text_input(key="music_title_filter").input("hardy").run()
    click(app, "music_select_all_results")
    assert selected(app, "music") == ticked(app, "music") == {"900", "901", "902"}


def test_changing_library_drops_the_selection(server, app):
    app.checkbox(key="movie_sel_154").check().run()
    click(app, "movie_apply_batch")
    app.selectbox(key="movie_section_label").select("4K Movies (#3)").run()
    assert selected(app) == set()
    assert not has_button(app, "movie_confirm_yes")
    app.selectbox(key="movie_section_label").select("Movies (#1)").run()
    assert selected(app) == ticked(app) == set()
    assert server.writes == []


def test_nothing_is_written_before_confirming(server, app):
    app.checkbox(key="movie_sel_154").check().run()
    app.date_input(key="movie_batch_date").set_value(BATCH_DAY).run()
    click(app, "movie_apply_batch")
    assert "Set 1 item in Movies to 2015-01-01 and lock the date?" in texts(app.warning)
    assert server.writes == []
    click(app, "movie_confirm_no")
    assert not has_button(app, "movie_confirm_yes")
    assert server.writes == []


def test_undo_from_the_page_restores_a_batch(server, app):
    before = server.dates()
    click(app, "movie_select_page")
    apply_batch(app)
    assert server.dates() != before
    click(app, "batch_undo_1")
    assert "Updated 20 of 20 items." in texts(app.success)
    assert server.dates() == before
    assert app.button(key="batch_undo_1").disabled


def test_unticking_lock_unlocks(server, app):
    server.items["154"]["locked"] = True
    app.checkbox(key="movie_lock_added").uncheck().run()
    app.date_input(key="movie_date_154").set_value(BATCH_DAY).run()
    assert server.items["154"]["locked"] is False


def test_row_edit_keeps_the_time_and_can_be_undone(server, app):
    before = server.dates()
    old = datetime.datetime.fromtimestamp(before["154"][0], tz=ZONE)
    app.date_input(key="movie_date_154").set_value(BATCH_DAY).run()
    new = datetime.datetime.fromtimestamp(server.items["154"]["addedAt"], tz=ZONE)
    assert (new.date(), new.time()) == (BATCH_DAY, old.time())
    click(app, "batch_undo_1")
    assert server.dates() == before


def test_row_moved_to_today_is_never_in_the_future(server, env):
    now = datetime.datetime.now(tz=ZONE)
    late = datetime.datetime(2026, 1, 1, 23, 59, 59, tzinfo=ZONE)
    server.items["154"]["addedAt"] = int(late.timestamp())
    app = open_app()
    app.date_input(key="movie_date_154").set_value(now.date()).run()
    written = server.items["154"]["addedAt"]
    assert now.timestamp() - 1 <= written <= datetime.datetime.now().timestamp()


def test_failed_row_edit_shows_the_date_plex_still_has(server, app):
    old = app.date_input(key="movie_date_154").value
    server.failures["PUT"] = 401
    app.date_input(key="movie_date_154").set_value(BATCH_DAY).run()
    assert any("Plex refused the token" in text for text in texts(app.error))
    assert app.date_input(key="movie_date_154").value == old
    assert not has_button(app, "batch_resume_1")


def test_rows_show_new_dates_right_after_a_batch(server, app):
    click(app, "movie_select_all_results")
    apply_batch(app)
    shown = [d.value for d in app.date_input if d.key.startswith("movie_date_")]
    assert len(shown) == 20 and set(shown) == {BATCH_DAY}


def test_batch_left_by_a_closed_tab_can_resume(server, app, runner):
    batch_id = runner.start(
        MOVIES_SECTION,
        MOVIE,
        "Movies",
        [Target(str(key), 5, True) for key in range(100, 135)],
    )
    runner.step(batch_id, limit=8)

    app = open_app()
    assert len(server.written_ids()) == 8
    assert "Batch #1 is unfinished: 8 of 35 items updated." in texts(app.warning)
    click(app, "batch_resume_1")
    assert "Updated 35 of 35 items." in texts(app.success)
    assert len(set(server.written_ids())) == 35


def test_resumed_batch_keeps_its_pace(server, app, runner, monkeypatch):
    pauses = []
    monkeypatch.setattr("time.sleep", pauses.append)
    targets = [Target(str(key), 5, True) for key in range(100, 106)]
    runner.start(MOVIES_SECTION, MOVIE, "Movies", targets, max_per_min=120)
    app = open_app()
    click(app, "batch_resume_1")
    assert [len(w.query["id"].split(",")) for w in server.writes] == [2, 2, 2]
    assert pauses.count(1.0) == 2


def test_batch_ended_early_can_be_undone(server, app, runner):
    before = server.dates()
    targets = [Target(str(key), 5, True) for key in range(100, 135)]
    runner.step(runner.start(MOVIES_SECTION, MOVIE, "Movies", targets), limit=8)
    app = open_app()
    click(app, "batch_end_1")
    assert not has_button(app, "batch_resume_1")
    click(app, "batch_undo_1")
    assert "Updated 8 of 8 items." in texts(app.success)
    assert server.dates() == before


def test_refused_token_stops_a_batch_and_offers_to_resume(server, app):
    click(app, "movie_select_all_results")
    server.failures["PUT"] = 401
    apply_batch(app)
    assert len(server.writes) == 1
    assert any("Plex refused the token" in text for text in texts(app.error))
    server.failures.clear()
    click(app, "batch_resume_1")
    assert "Updated 55 of 55 items." in texts(app.success)


def test_dates_are_read_only_when_changes_cannot_be_logged(
    server, env, tmp_path, monkeypatch
):
    blocker = tmp_path / "file"
    blocker.write_text("")
    monkeypatch.setenv("PLEX_DATA_DIR", str(blocker))
    app = open_app()
    assert any("Dates are read-only" in text for text in texts(app.error))
    assert app.button(key="movie_apply_batch").disabled
    assert app.date_input(key="movie_date_154").disabled


def test_log_holds_no_token(server, app):
    app.date_input(key="movie_date_154").set_value(BATCH_DAY).run()
    assert b"test-token" not in ChangeLog().path.read_bytes()


def test_token_never_reaches_the_browser(server, env):
    for key in range(135, 155):
        server.add_poster(key)
    server.items["154"]["thumb"] = "https://images.example.com/154.jpg"
    app = open_app()
    sent = sent_to_browser(app)
    assert sent.count("/media/") == 19
    assert "https://images.example.com/154.jpg" in sent
    assert "test-token" not in sent and server.url not in sent

    downloads = sum("/thumb/" in r.path for r in server.requests)
    app.run()
    assert sent_to_browser(app).count("/media/") == 19
    assert sum("/thumb/" in r.path for r in server.requests) == downloads == 19


def test_page_works_when_posters_fail(server, env):
    server.items["153"]["thumb"] = "/library/metadata/153/thumb/1"
    server.items["154"]["thumb"] = "not a path"
    app = open_app()
    assert not app.error
    assert "/media/" not in sent_to_browser(app)


def page_label(app):
    (label,) = {m.value for m in app.markdown if m.value.startswith("Page ")}
    return label


def test_filter_or_library_change_returns_to_the_first_page(server, app):
    for key in range(100, 125):
        server.items[str(key)]["year"] = 2005
    click(app, "movie_top_next")
    click(app, "movie_top_next")
    assert page_label(app) == "Page 3 of 3 - Total 55"
    app.text_input(key="movie_year_filter").input("2005").run()
    assert page_label(app) == "Page 1 of 2 - Total 25"
    click(app, "movie_top_next")
    app.text_input(key="movie_year_filter").input("").run()
    assert page_label(app) == "Page 1 of 3 - Total 55"
    click(app, "movie_top_next")
    app.selectbox(key="movie_page_size").select(50).run()
    assert page_label(app) == "Page 1 of 2 - Total 55"
    click(app, "movie_top_next")
    app.selectbox(key="movie_section_label").select("4K Movies (#3)").run()
    assert page_label(app) == "Page 1 of 1 - Total 30"
    assert len(ticked(app)) == 0 and has_button(app, "movie_select_page")


def test_page_that_no_longer_exists_shows_the_last_one(server, app):
    click(app, "movie_top_next")
    click(app, "movie_top_next")
    for key in range(115, 155):
        del server.items[str(key)]
    st.cache_data.clear()
    app.run()
    assert not app.exception
    assert page_label(app) == "Page 1 of 1 - Total 15"
    assert has_button(app, "movie_select_page")


def test_go_to_page_follows_the_page_and_keeps_what_was_typed(app):
    def shown():
        return [
            app.number_input(key=f"movie_{p}_goto").value for p in ("top", "bottom")
        ]

    click(app, "movie_top_next")
    assert shown() == [2, 2]
    app.number_input(key="movie_bottom_goto").set_value(3).run()
    assert page_label(app).startswith("Page 2 ") and shown() == [2, 3]
    click(app, "movie_bottom_go")
    assert page_label(app).startswith("Page 3 ") and shown() == [3, 3]


def test_failed_fetch_keeps_the_page(server, app):
    click(app, "movie_top_next")
    server.failures["GET"] = 500
    st.cache_data.clear()
    app.run()
    assert app.error and not app.exception
    server.failures.clear()
    app.run()
    assert page_label(app).startswith("Page 2 ")


def test_titles_are_shown_as_text(server, env):
    server.items["154"]["title"] = "<i>Harry</i> & <img src=x>"
    app = open_app()
    (row,) = [m.value for m in app.markdown if "Harry" in m.value]
    assert "&lt;i&gt;Harry&lt;/i&gt; &amp; &lt;img src=x&gt;" in row
    app.date_input(key="movie_date_154").set_value(BATCH_DAY).run()
    assert app.toast[0].value == r"Saved \<i\>Harry\</i\> & \<img src=x\>"


def test_added_time_is_readable(server, app):
    added = datetime.datetime.fromtimestamp(server.items["154"]["addedAt"], tz=ZONE)
    (chips,) = [m.value for m in app.markdown if "ID: 154" in m.value]
    assert added.strftime("Added On: %Y-%m-%d %H:%M %Z") in chips
