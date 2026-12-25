"""Streamlit UI for browsing and batch-editing Plex 'addedAt' dates.

Highlights
- Server-side pagination (container start/size)
- Lightweight per-page title filter
- Selection persists across pages, with batch updates and rate limiting
- Every write is logged first, so it can resume or be undone
- URL query params for pager navigation
"""

import datetime
from zoneinfo import ZoneInfo
import os
import sqlite3
import time
from contextlib import closing
from typing import Callable, Dict, List, Optional, Set, Tuple

import requests
import streamlit as st
from streamlit.delta_generator import DeltaGenerator

from batch_runner import BatchRunner
from change_log import Batch, ChangeLog, Target, default_data_dir
from plex_api import MAX_IDS_PER_WRITE, PlexAPI, item_title
from posters import PosterCache
from string import Template

# Session state key for the batch this page is working through, on any tab.
ACTIVE_BATCH_KEY = "active_batch"

POSTER_WIDTH = 110
SECONDS_PER_MINUTE = 60

st.set_page_config(page_title="Plex Added Date Manager", layout="wide")


def _embed_html(html: str, *, height: int = 0, width: str = "content") -> None:
    st.iframe(html, width=width, height=height)


# Lightweight styling
st.markdown(
    """
    <style>
    .meta { color:#6b7280; font-size:0.9rem; margin:4px 0 0; }
    .title-row h3 { margin-bottom: 2px; }
    .subtle { color:#6b7280; }
    .chip { display:inline-block; background:#eef2ff; color:#3730a3; padding:2px 8px; border-radius:12px; font-size:0.75rem; margin-right:6px; }
    /* Leave room for fixed mini-pager at top */
    .block-container { padding-top: 3.0rem; }
    </style>
    """,
    unsafe_allow_html=True,
)


def _safe_rerun() -> None:
    try:
        if hasattr(st, "rerun"):
            st.rerun()
            return
        if hasattr(st, "experimental_rerun"):
            st.experimental_rerun()
            return
    except Exception:
        pass


def _nav(
    prefix: str,
    position: str,
    cfg: Dict,
    total_pages: int,
    total: int,
    page_state_key: str,
) -> None:
    nav_l, nav_c, nav_r = st.columns([1, 2, 2])
    with nav_l:
        if st.button(
            "< Prev", key=f"{prefix}_{position}_prev", disabled=cfg["page"] <= 1
        ):
            st.session_state[page_state_key] = max(1, int(cfg["page"]) - 1)
            _safe_rerun()
    with nav_c:
        st.write(f"Page {cfg['page']} of {total_pages} - Total {total}")
    with nav_r:
        goto = st.number_input(
            "Go to page",
            min_value=1,
            max_value=max(1, int(total_pages)),
            value=int(min(max(1, int(cfg["page"])), max(1, int(total_pages)))),
            step=1,
            key=f"{prefix}_{position}_goto",
        )
        if st.button("Go", key=f"{prefix}_{position}_go"):
            st.session_state[page_state_key] = int(goto)
            _safe_rerun()
        if st.button(
            "Next >",
            key=f"{prefix}_{position}_next",
            disabled=int(cfg["page"]) >= int(total_pages),
        ):
            st.session_state[page_state_key] = min(
                int(total_pages), int(cfg["page"]) + 1
            )
            _safe_rerun()


def _qp_get() -> Dict[str, List[str]]:
    try:
        return dict(st.query_params)
    except Exception:
        try:
            return st.experimental_get_query_params()  # type: ignore[attr-defined]
        except Exception:
            return {}


def _qp_set(params: Dict[str, str]) -> None:
    try:
        st.query_params.clear()
        for k, v in params.items():
            st.query_params[k] = v
    except Exception:
        try:
            st.experimental_set_query_params(**params)  # type: ignore[attr-defined]
        except Exception:
            pass


def _handle_query_nav(prefix: str, page_state_key: str, total_pages: int) -> None:
    q = _qp_get()
    nav_key = f"{prefix}_nav"
    goto_key = f"{prefix}_goto"
    changed = False
    if nav_key in q:
        val = (q.get(nav_key) or [""])[0]
        page = int(st.session_state[page_state_key])
        if val == "prev" and page > 1:
            st.session_state[page_state_key] = page - 1
            changed = True
        elif val == "next" and page < int(total_pages):
            st.session_state[page_state_key] = page + 1
            changed = True
    if goto_key in q:
        try:
            page = int((q.get(goto_key) or [""])[0])
            page = max(1, min(int(total_pages), page))
            st.session_state[page_state_key] = page
            changed = True
        except Exception:
            pass
    if changed:
        for k in [nav_key, goto_key]:
            if k in q:
                del q[k]
        _qp_set({k: (v[0] if isinstance(v, list) else v) for k, v in q.items()})
        _safe_rerun()


def _inject_fixed_pager(
    prefix: str, tab_label: str, page: int, total_pages: int
) -> None:
    nav_h = 48
    font_px = 13
    muted_px = 12
    pad_v = 6
    tpl = Template("""
        <style>
          #fixed-pager-$prefix {
            position: fixed; top: 0; left: 0; right: 0; height: ${nav_h}px;
            background: rgba(255,255,255,0.9); backdrop-filter: blur(4px);
            border-bottom: 1px solid #e5e7eb; z-index: 1000;
            display: flex; align-items: center; gap: 8px; padding: ${pad_v}px 12px; font-family: ui-sans-serif, system-ui; font-size: ${font_px}px;
          }
          #fixed-pager-$prefix input { width: 70px; }
          #fixed-pager-$prefix .spacer { flex: 1; }
          #fixed-pager-$prefix .muted { color:#6b7280; font-size: ${muted_px}px; }
          @media (max-width: 640px) { #fixed-pager-$prefix { font-size: ${muted_px}px; } }
        </style>
        <div id="fixed-pager-$prefix" style="display:none">
          <button class="prev" title="Prev">&lt; Prev</button>
          <span class="muted">$tab</span>
          <span>Page $page / $total</span>
          <span class="spacer"></span>
          <label>Go to</label>
          <input class="goto" type="number" min="1" max="$max" value="$page"/>
          <button class="go">Go</button>
          <button class="next" title="Next">Next &gt;</button>
        </div>
        <script>
          (function(){
            const tabLabel = "$tab";
            const prefix = "$prefix";
            const root = document.getElementById('fixed-pager-'+prefix);
            function activeTab(){
              const t = parent.document.querySelector('button[role="radio"][aria-selected="true"]');
              return t ? t.innerText.trim() : '';
            }
            function showIfActive(){
              const tabs = parent.document.querySelectorAll('button[role="radio"]');
              if (!tabs.length) { root.style.display = 'flex'; return; }
              root.style.display = (activeTab()===tabLabel)?'flex':'none';
            }
            function setParam(k,v){
              try {
                const url = new URL(parent.location);
                url.searchParams.set(k,v);
                parent.location.replace(url.toString());
              } catch(e){}
            }
            root.querySelector('.prev').addEventListener('click', ()=> setParam(prefix+'_nav','prev'));
            root.querySelector('.next').addEventListener('click', ()=> setParam(prefix+'_nav','next'));
            root.querySelector('.go').addEventListener('click', ()=> { const v = root.querySelector('.goto').value; if(v) setParam(prefix+'_goto', v); });
            window.addEventListener('keydown', (e)=>{
              if (parent.document.querySelector('button[role="radio"]') && activeTab()!==tabLabel) return;
              if (e.key==='ArrowLeft') setParam(prefix+'_nav','prev');
              if (e.key==='ArrowRight') setParam(prefix+'_nav','next');
              if (e.key==='Enter') {
                const el = root.querySelector('.goto');
                if (document.activeElement === el) { const v = el.value; if(v) setParam(prefix+'_goto', v); }
              }
            });
            setInterval(showIfActive, 400);
            showIfActive();
          })();
        </script>
        """)
    html = tpl.safe_substitute(
        prefix=str(prefix),
        tab=str(tab_label),
        page=str(page),
        total=str(total_pages),
        max=str(max(1, int(total_pages))),
        nav_h=str(nav_h),
        font_px=str(font_px),
        muted_px=str(muted_px),
        pad_v=str(pad_v),
    )
    try:
        _embed_html(html, height=nav_h, width="stretch")
    except Exception:
        pass


@st.cache_data(show_spinner=False, ttl=30)
def _cached_fetch(
    base_url: str,
    token: str,
    section_id: str,
    type_id: str,
    start: int,
    size: int,
    sort: str,
    year: str,
) -> Tuple[List[dict], int]:
    p = PlexAPI(base_url=base_url, token=token)
    filters = {"year": year} if year else None
    return p.fetch_items(
        section_id, type_id, start=start, size=size, sort=sort, filters=filters
    )


@st.cache_data(show_spinner=False, ttl=300)
def _cached_server_id(base_url: str, token: str) -> str:
    return PlexAPI(base_url=base_url, token=token).get_server_id()


@st.cache_resource(show_spinner=False)
def _poster_cache() -> PosterCache:
    return PosterCache()


PAGE_SIZE_OPTIONS = (20, 50, 100)


def configured_timezone_name() -> str:
    return os.environ.get("PLEX_TIMEZONE", "UTC").strip() or "UTC"


def app_timezone() -> ZoneInfo:
    name = configured_timezone_name()
    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo("UTC")


def _today() -> datetime.date:
    return datetime.datetime.now(app_timezone()).date()


def _to_unix(value: datetime.date, *, end_of_day: bool = False) -> int:
    clock = datetime.time.max if end_of_day else datetime.time.min
    moment = datetime.datetime.combine(value, clock, tzinfo=app_timezone())
    return int(moment.timestamp())


def _move_to_day(added_at: Optional[int], day: datetime.date) -> int:
    """Return day at the time of day the item already had, never in the future."""
    if not added_at:
        return _to_unix(day)
    clock = datetime.datetime.fromtimestamp(int(added_at), tz=app_timezone()).time()
    moment = datetime.datetime.combine(day, clock, tzinfo=app_timezone())
    return min(int(moment.timestamp()), int(time.time()))


def _twenty_years_ago(today: datetime.date) -> datetime.date:
    try:
        return today.replace(year=today.year - 20)
    except ValueError:
        return today.replace(year=today.year - 20, day=28)


def _added_date_bounds(
    value: datetime.date,
) -> Tuple[datetime.date, datetime.date, datetime.date]:
    """Return the earliest selectable date, today, and a value inside that span.

    The calendar always reaches 20 years before today and never past today.
    An added date older than that stays visible so the control can still render.
    """
    today = _today()
    earliest = min(_twenty_years_ago(today), value)
    chosen = min(max(value, earliest), today)
    return earliest, today, chosen


def _default_page_size() -> int:
    raw = os.environ.get("PLEX_PAGE_SIZE", "20")
    try:
        size = int(raw)
    except (TypeError, ValueError):
        return PAGE_SIZE_OPTIONS[0]
    if size in PAGE_SIZE_OPTIONS:
        return size
    return PAGE_SIZE_OPTIONS[0]


def _library_state(prefix: str, section_id: str) -> Dict:
    return {
        f"{prefix}_page": 1,
        f"{prefix}_page_size": _default_page_size(),
        f"{prefix}_selected": set(),
        f"{prefix}_sort": "addedAt:desc",
        f"{prefix}_year_filter": "",
        f"{prefix}_title_filter": "",
        f"{prefix}_section": section_id,
        f"{prefix}_lock_added": True,
    }


def _init_state() -> None:
    st.session_state.setdefault("show_images", True)
    defaults = {}
    defaults.update(
        _library_state("movie", os.environ.get("PLEX_MOVIE_SECTION_ID", "1"))
    )
    defaults.update(_library_state("show", os.environ.get("PLEX_TV_SECTION_ID", "2")))
    defaults.update(
        _library_state("music", os.environ.get("PLEX_MUSIC_SECTION_ID", ""))
    )
    for k, v in defaults.items():
        st.session_state.setdefault(k, v)


def _controls(prefix: str, *, sections: List[dict], section_type: str) -> Dict:
    section_key = f"{prefix}_section"
    page_key = f"{prefix}_page"
    page_size_key = f"{prefix}_page_size"
    sort_key = f"{prefix}_sort"
    year_key = f"{prefix}_year_filter"
    title_key = f"{prefix}_title_filter"
    lock_key = f"{prefix}_lock_added"

    # Section dropdown (filtered by library type: movie, show, artist, ...)
    typed = [s for s in sections if s.get("type") == section_type]
    labels = [f"{s['title']} (#{s['key']})" for s in typed]
    label_to_key = {f"{s['title']} (#{s['key']})": s["key"] for s in typed}

    r1c1, r1c2, r1c3, r1c4, r1c5, r1c6 = st.columns([2.4, 1, 1.2, 1, 1.4, 1])
    with r1c1:
        if labels:
            # preserve current selection if possible
            curr = st.session_state.get(section_key)
            try:
                idx = labels.index(
                    next(lbl for lbl in labels if label_to_key[lbl] == curr)
                )
            except Exception:
                idx = 0
            chosen = st.selectbox(
                "Section", options=labels, index=idx, key=f"{prefix}_section_label"
            )
            st.session_state[section_key] = label_to_key[chosen]
        else:
            st.text_input("Section ID", key=section_key)
    with r1c2:
        st.selectbox("Page Size", list(PAGE_SIZE_OPTIONS), key=page_size_key)
    with r1c3:
        st.selectbox(
            "Sort",
            [
                "addedAt:desc",
                "addedAt:asc",
                "titleSort:asc",
                "titleSort:desc",
                "year:desc",
                "year:asc",
            ],
            key=sort_key,
        )
    with r1c4:
        st.text_input("Year", key=year_key, placeholder="e.g. 2021")
    with r1c5:
        st.text_input("Title contains", key=title_key)
    with r1c6:
        st.checkbox("Show images", key="show_images", persist_state="session")

    r2c1, r2c2, r2c3 = st.columns([1, 1, 3])
    with r2c1:
        st.checkbox("Lock added date", key=lock_key)

    def _reset_filters(
        year_key=year_key,
        title_key=title_key,
        sort_key=sort_key,
        page_key=page_key,
    ):
        st.session_state[year_key] = ""
        st.session_state[title_key] = ""
        st.session_state[sort_key] = "addedAt:desc"
        st.session_state[page_key] = 1

    with r2c2:
        st.button("Reset Filters", key=f"{prefix}_reset", on_click=_reset_filters)
    with r2c3:
        st.caption("Tip: Use the pager to jump to any page.")

    return {
        "section_id": st.session_state[section_key],
        "page": st.session_state[page_key],
        "page_size": st.session_state[page_size_key],
        "sort": st.session_state[sort_key],
        "year": st.session_state[year_key],
        "title": st.session_state[title_key],
        "show_images": st.session_state["show_images"],
        "lock": st.session_state[lock_key],
    }


def _matches_title(item: dict, title_filter: str) -> bool:
    """Match the way every row is shown, so buttons act on what is visible."""
    text = f"{item.get('parentTitle', '')} {item.get('title', '')}"
    return title_filter in text.lower()


def _count_items(count: int) -> str:
    return f"{count} item" if count == 1 else f"{count} items"


def _describe_error(error: Exception) -> str:
    response = getattr(error, "response", None)
    if response is None:
        return str(error)
    if response.status_code in (
        requests.codes.unauthorized,
        requests.codes.forbidden,
    ):
        return f"Plex refused the token (HTTP {response.status_code})."
    return f"Plex answered HTTP {response.status_code}."


def _find_items(
    plex: PlexAPI,
    section_id: str,
    type_id: str,
    *,
    page_size: int,
    sort: str,
    year: str,
    matches: Callable[[dict], bool],
) -> Set[str]:
    """Return the ids of every matching item in the library, across all pages."""
    found: Set[str] = set()
    progress = st.progress(0)
    start = 0
    while True:
        batch_items, total = plex.fetch_items(
            section_id,
            type_id,
            start=start,
            size=page_size,
            sort=sort,
            filters=({"year": year} if year else None),
        )
        found.update(
            str(item["ratingKey"])
            for item in batch_items
            if item.get("ratingKey") and matches(item)
        )
        start += page_size
        if start >= total:
            break
        progress.progress(min(100, int(start * 100 / max(1, total))))
    progress.progress(100)
    return found


# --- Selection ---
# The set in session state is the only record of what is selected. Row checkboxes
# are drawn from it on every run and change it only through their callback.
def _toggle_item(select_key: str, rating_key: str, checkbox_key: str) -> None:
    if st.session_state[checkbox_key]:
        st.session_state[select_key].add(rating_key)
    else:
        st.session_state[select_key].discard(rating_key)


def _select_items(select_key: str, rating_keys: List[str]) -> None:
    st.session_state[select_key].update(rating_keys)


def _deselect_items(select_key: str, rating_keys: List[str]) -> None:
    st.session_state[select_key].difference_update(rating_keys)


def _drop_selection_from_other_library(prefix: str, section_id: str) -> None:
    owner_key = f"{prefix}_selected_section"
    if st.session_state.get(owner_key) != section_id:
        st.session_state[f"{prefix}_selected"] = set()
        st.session_state.pop(f"{prefix}_confirm", None)
        st.session_state[owner_key] = section_id


# --- Writes ---
def _open_runner(plex: PlexAPI) -> Optional[BatchRunner]:
    """Return a runner, or None when changes could not be logged and undone."""
    try:
        log = ChangeLog()
    except (OSError, sqlite3.Error) as e:
        st.error(
            f"Dates are read-only because the change log in {default_data_dir()} "
            f"cannot be written: {e}"
        )
        return None
    try:
        server_id = _cached_server_id(plex.base_url, plex.token)
    except (requests.RequestException, ValueError) as e:
        st.error(f"Dates are read-only until Plex can be reached: {_describe_error(e)}")
        return None
    return BatchRunner(plex, log, server_id)


def _activate_batch(batch_id: int) -> None:
    st.session_state[ACTIVE_BATCH_KEY] = batch_id


def _deactivate_batch() -> None:
    st.session_state.pop(ACTIVE_BATCH_KEY, None)


def _confirm_batch(
    runner: BatchRunner,
    prefix: str,
    section_id: str,
    type_id: str,
    label: str,
    targets: List[Target],
    max_per_min: int,
) -> None:
    if ACTIVE_BATCH_KEY in st.session_state:
        st.warning("Another batch is still running. Try again when it finishes.")
        return
    _activate_batch(runner.start(section_id, type_id, label, targets, max_per_min))
    st.session_state.pop(f"{prefix}_confirm", None)
    st.session_state[f"{prefix}_selected"] = set()


def _undo_batch(runner: BatchRunner, batch_id: int) -> None:
    if ACTIVE_BATCH_KEY in st.session_state:
        st.warning("Another batch is still running. Try again when it finishes.")
        return
    _activate_batch(runner.start_undo(batch_id))


def _skip_summary(runner: BatchRunner, batch_id: int) -> str:
    notes = runner.log.skip_notes(batch_id)
    return "; ".join(f"{items} skipped, {note}" for note, items in notes.items())


def _save_row_date(
    runner: BatchRunner,
    section_id: str,
    type_id: str,
    item: dict,
    date_key: str,
    lock_added: bool,
) -> None:
    title = item_title(item)
    day = st.session_state[date_key]
    target = Target(
        rating_key=str(item["ratingKey"]),
        added_at=_move_to_day(item.get("addedAt"), day),
        locked=lock_added,
    )
    try:
        batch_id = runner.start(section_id, type_id, f"{title} to {day}", [target])
        try:
            batch = runner.run(batch_id)
        finally:
            runner.log.close(batch_id)
            _cached_fetch.clear()
    except (requests.RequestException, sqlite3.Error, ValueError) as e:
        st.error(f"Failed to save {title}: {_describe_error(e)}")
        return
    if batch.written:
        st.toast(f"Saved {title}")
    else:
        st.error(f"{title} was not changed: {_skip_summary(runner, batch_id)}.")


def _run_active_batch(runner: BatchRunner) -> None:
    """Work through the active batch, if there is one.

    Any click makes Streamlit abandon this run and start another. The batch is
    still active then, so the next run carries on from the last logged step.
    """
    slot = st.empty()
    batch_id = st.session_state.get(ACTIVE_BATCH_KEY)
    if batch_id is None:
        return
    max_per_min = runner.log.get_batch(batch_id).max_per_min
    limit = MAX_IDS_PER_WRITE
    pause = 0.0
    if max_per_min:
        limit = min(limit, max(1, max_per_min // SECONDS_PER_MINUTE))
        pause = limit * SECONDS_PER_MINUTE / max_per_min

    with slot.container():
        progress = st.progress(0, text="Updating Plex...")
        st.button("Stop", key="active_batch_stop", on_click=_deactivate_batch)
    try:
        # Reading session state lets Streamlit end a run that a click replaced, so
        # nothing more is sent after Stop.
        while st.session_state.get(ACTIVE_BATCH_KEY) == batch_id:
            batch = runner.step(batch_id, limit)
            if batch.closed:
                break
            progress.progress(
                batch.finished_items / batch.total,
                text=f"Updating Plex: {batch.finished_items} of {batch.total}",
            )
            time.sleep(pause)
        else:
            return
    except (requests.RequestException, sqlite3.Error, ValueError) as e:
        _deactivate_batch()
        slot.error(f"Batch #{batch_id} stopped. {_describe_error(e)}")
        return
    finally:
        _cached_fetch.clear()
    _deactivate_batch()
    message = f"Updated {batch.written} of {_count_items(batch.total)}."
    skipped = _skip_summary(runner, batch_id)
    if skipped:
        slot.warning(f"{message} {skipped}.")
    else:
        slot.success(message)


def _render_unfinished_batches(runner: BatchRunner) -> None:
    for batch in runner.unfinished():
        if batch.id == st.session_state.get(ACTIVE_BATCH_KEY):
            continue
        st.warning(
            f"Batch #{batch.id} is unfinished: {batch.written} of "
            f"{_count_items(batch.total)} updated."
        )
        resume, stop, _space = st.columns([1, 1, 4])
        with resume:
            st.button(
                "Resume",
                key=f"batch_resume_{batch.id}",
                on_click=_activate_batch,
                args=(batch.id,),
            )
        with stop:
            st.button(
                "End it here",
                key=f"batch_end_{batch.id}",
                on_click=runner.log.close,
                args=(batch.id,),
            )


def _describe_batch(batch: Batch) -> str:
    created = datetime.datetime.fromtimestamp(batch.created_at, tz=app_timezone())
    parts = [f"#{batch.id}", created.strftime("%Y-%m-%d %H:%M"), batch.label]
    parts.append(f"{batch.written} of {batch.total} updated")
    if batch.recorded:
        parts.append(f"{batch.recorded} unconfirmed")
    if batch.undone:
        parts.append("undone")
    return " | ".join(parts)


def _render_recent_changes(runner: BatchRunner) -> None:
    batches = runner.log.recent(runner.server_id)
    if not batches:
        return
    with st.expander("Recent changes", expanded=False):
        st.caption(
            "Undo puts back the exact date, time, and lock each item had. Items "
            "whose date changed again since are left alone."
        )
        for batch in batches:
            text, action = st.columns([5, 1])
            with text:
                st.text(_describe_batch(batch))
            with action:
                st.button(
                    "Undo",
                    key=f"batch_undo_{batch.id}",
                    disabled=not batch.can_undo,
                    on_click=_undo_batch,
                    args=(runner, batch.id),
                )


# --- Posters ---
# A place on the page that is still waiting for the poster at this Plex path.
PosterSlot = Tuple[str, DeltaGenerator]


def _place_poster(plex: PlexAPI, path: str) -> Optional[PosterSlot]:
    """Show a poster, or return the slot to fill once it has been downloaded."""
    if path.startswith(("http://", "https://")):
        # Not a path on the Plex server, so it must not get the token.
        st.image(path, width=POSTER_WIDTH)
        return None
    image = _poster_cache().get(plex, path)
    if image:
        st.image(image, width=POSTER_WIDTH)
        return None
    return path, st.empty()


def _fill_posters(plex: PlexAPI, waiting: List[PosterSlot]) -> None:
    """Download missing posters after the page is drawn, so it is usable sooner."""
    if not waiting:
        return
    slots: Dict[str, List[DeltaGenerator]] = {}
    for path, slot in waiting:
        slots.setdefault(path, []).append(slot)
    # A poster is not worth retrying while the page waits.
    source = PlexAPI(plex.base_url, plex.token, max_retries=0)
    with closing(_poster_cache().load(source, slots)) as posters:
        for path, image in posters:
            for slot in slots[path]:
                slot.image(image, width=POSTER_WIDTH)


def _render_items(
    plex: PlexAPI,
    runner: Optional[BatchRunner],
    items: List[dict],
    *,
    library: str,
    type_id: str,
    select_key: str,
    key_prefix: str,
    show_images: bool,
    lock_added: bool,
    section_id: str,
    sort: str,
    year: str,
    title_filter: str,
    page_size: int,
) -> List[PosterSlot]:
    cols_widths = [0.2, 0.8]
    waiting: List[PosterSlot] = []
    selected: Set[str] = st.session_state[select_key]
    items = [item for item in items if item.get("ratingKey")]
    page_keys = [str(item["ratingKey"]) for item in items]

    def _find(matches: Callable[[dict], bool]) -> Set[str]:
        return _find_items(
            plex,
            section_id,
            type_id,
            page_size=page_size,
            sort=sort,
            year=year,
            matches=lambda i: _matches_title(i, title_filter) and matches(i),
        )

    # Batch controls
    confirm_key = f"{key_prefix}_confirm"
    left, mid, right = st.columns([2, 3, 2])
    with left:
        b1, b2 = st.columns(2)
        with b1:
            st.button(
                "Select page",
                key=f"{key_prefix}_select_page",
                on_click=_select_items,
                args=(select_key, page_keys),
                width="stretch",
            )
            st.button(
                "Clear page",
                key=f"{key_prefix}_clear_page",
                on_click=_deselect_items,
                args=(select_key, page_keys),
                width="stretch",
            )
        with b2:
            select_results = st.button(
                "Select results",
                key=f"{key_prefix}_select_all_results",
                help="Select every item that matches the filters, on all pages.",
                width="stretch",
            )
            if st.button("Clear all", key=f"{key_prefix}_clear_all", width="stretch"):
                selected.clear()
        if select_results:
            found = _find(lambda _item: True)
            selected.update(found)
            st.success(f"Selected {_count_items(len(found))} matching the filters.")
    with mid:
        batch_min, batch_max, _batch_value = _added_date_bounds(_today())
        batch_date = st.date_input(
            "Batch date",
            value=_today(),
            min_value=batch_min,
            max_value=batch_max,
            key=f"{key_prefix}_batch_date",
        )
        max_per_min = st.number_input(
            "Max/min (0=unlimited)",
            min_value=0,
            value=0,
            step=30,
            key=f"{key_prefix}_max_per_min",
        )

    # Date range selection (advanced)
    with st.expander("Select by Added date range", expanded=False):
        presets = st.columns([1, 1, 1, 1, 1, 1, 1])
        today = _today()
        # Preset handlers
        preset_actions = {
            "Last 7": (today - datetime.timedelta(days=7), today),
            "Last 30": (today - datetime.timedelta(days=30), today),
            "Last 90": (today - datetime.timedelta(days=90), today),
            "Last 365": (today - datetime.timedelta(days=365), today),
            "This Year": (datetime.date(today.year, 1, 1), today),
        }
        keys = list(preset_actions.keys())
        for i, name in enumerate(keys):
            with presets[i]:
                if st.button(name, key=f"{key_prefix}_preset_{name}"):
                    start, end = preset_actions[name]
                    st.session_state[f"{key_prefix}_range_from"] = start
                    st.session_state[f"{key_prefix}_range_to"] = end
        with presets[-2]:
            if st.button("Older >1y", key=f"{key_prefix}_preset_older"):
                st.session_state[f"{key_prefix}_range_from"] = (
                    today - datetime.timedelta(days=365 * 50)
                )
                st.session_state[f"{key_prefix}_range_to"] = today - datetime.timedelta(
                    days=365
                )
        with presets[-1]:
            if st.button("Clear", key=f"{key_prefix}_preset_clear"):
                st.session_state.pop(f"{key_prefix}_range_from", None)
                st.session_state.pop(f"{key_prefix}_range_to", None)

        rc1, rc2 = st.columns(2)
        with rc1:
            range_from = st.date_input(
                "From",
                key=f"{key_prefix}_range_from",
                value=st.session_state.get(
                    f"{key_prefix}_range_from", today - datetime.timedelta(days=365)
                ),
            )
        with rc2:
            range_to = st.date_input(
                "To",
                key=f"{key_prefix}_range_to",
                value=st.session_state.get(f"{key_prefix}_range_to", today),
            )
        act1, act2 = st.columns(2)

        def _find_range() -> Set[str]:
            start_ts = _to_unix(range_from)
            end_ts = _to_unix(range_to, end_of_day=True)
            return _find(lambda i: start_ts <= int(i.get("addedAt") or 0) <= end_ts)

        with act1:
            if st.button("Select range", key=f"{key_prefix}_select_range"):
                found = _find_range()
                selected.update(found)
                st.success(f"Selected {_count_items(len(found))} in range.")
        with act2:
            if st.button("Deselect range", key=f"{key_prefix}_deselect_range"):
                found = _find_range()
                selected.difference_update(found)
                st.success(f"Deselected {_count_items(len(found))} in range.")

    # Drawn last so the count includes everything the buttons above selected.
    with right:
        st.caption(f"Selected: {len(selected)}")
        if st.button(
            "Apply to selected",
            key=f"{key_prefix}_apply_batch",
            disabled=runner is None,
        ):
            if selected:
                st.session_state[confirm_key] = True
            else:
                st.warning("No items selected.")
        if runner and selected and st.session_state.get(confirm_key):
            lock_text = "lock" if lock_added else "unlock"
            st.warning(
                f"Set {_count_items(len(selected))} in {library} to {batch_date} "
                f"and {lock_text} the date?"
            )
            new_unix = _to_unix(batch_date)
            # The arguments are fixed when the button is drawn, so confirming
            # applies what the message says.
            st.button(
                f"Update {_count_items(len(selected))}",
                key=f"{key_prefix}_confirm_yes",
                type="primary",
                on_click=_confirm_batch,
                args=(
                    runner,
                    key_prefix,
                    section_id,
                    type_id,
                    f"{library} to {batch_date}",
                    [Target(k, new_unix, lock_added) for k in sorted(selected)],
                    int(max_per_min),
                ),
            )
            st.button(
                "Cancel",
                key=f"{key_prefix}_confirm_no",
                on_click=st.session_state.pop,
                args=(confirm_key, None),
            )

    # Render list
    for item in items:
        rating_key = str(item["ratingKey"])
        cols = st.columns(cols_widths)
        with cols[0]:
            checkbox_key = f"{key_prefix}_sel_{rating_key}"
            st.session_state[checkbox_key] = rating_key in selected
            st.checkbox(
                "Select",
                key=checkbox_key,
                on_change=_toggle_item,
                args=(select_key, rating_key, checkbox_key),
            )
            if show_images and item.get("thumb"):
                slot = _place_poster(plex, item["thumb"])
                if slot:
                    waiting.append(slot)
        with cols[1]:
            item_year = item.get("year")
            rel = item.get("originallyAvailableAt") or "-"
            name = item_title(item)
            display = f"{name} ({item_year})" if item_year else name
            st.markdown(
                f"<div class='title-row'><h3>{display}</h3></div>",
                unsafe_allow_html=True,
            )

            # Added (inline editable)
            added_at = item.get("addedAt")
            if added_at:
                added_dt = datetime.datetime.fromtimestamp(
                    int(added_at), tz=app_timezone()
                )
            else:
                added_dt = datetime.datetime.now(app_timezone())

            # Always show the date Plex holds, not one left over from an edit.
            date_key = f"{key_prefix}_date_{rating_key}"
            minimum, maximum, chosen = _added_date_bounds(added_dt.date())
            st.session_state[date_key] = chosen
            st.date_input(
                "Added",
                key=date_key,
                min_value=minimum,
                max_value=maximum,
                disabled=runner is None,
                on_change=_save_row_date,
                args=(runner, section_id, type_id, item, date_key, lock_added),
            )

            if added_at:
                added_on = datetime.datetime.fromtimestamp(
                    int(added_at), tz=app_timezone()
                )
                added_on_label = added_on.strftime("%Y-%m-%d %HH:%M %Z")
            else:
                added_on_label = "-"

            # Secondary info chips
            st.markdown(
                f"""
                <span class='chip'>Release: {rel}</span>
                <span class='chip'>ID: {rating_key}</span>
                <span class='chip'>Added On: {added_on_label}</span>
                """,
                unsafe_allow_html=True,
            )
    return waiting


def _library_title(sections: List[dict], section_id: str) -> Optional[str]:
    return next((s["title"] for s in sections if s["key"] == section_id), None)


def main() -> None:
    hdr_l, hdr_r = st.columns([4, 1])
    with hdr_l:
        st.markdown(
            "<h3 style='margin-bottom:0.25rem'>Plex Added Date Manager</h3>",
            unsafe_allow_html=True,
        )
    with hdr_r:
        if st.button("Reset All"):
            for k in list(st.session_state.keys()):
                if (
                    k.startswith("movie_")
                    or k.startswith("show_")
                    or k.startswith("music_")
                ):
                    st.session_state.pop(k, None)
            try:
                st.query_params.clear()
            except Exception:
                try:
                    st.experimental_set_query_params()  # type: ignore[attr-defined]
                except Exception:
                    pass
            st.rerun()
    _init_state()

    plex = PlexAPI()
    tz_name = configured_timezone_name()
    try:
        ZoneInfo(tz_name)
    except Exception:
        st.warning(
            f"PLEX_TIMEZONE {tz_name!r} is not a recognized timezone. Using UTC."
        )
    if not plex.base_url or not plex.token:
        st.error("Missing PLEX_BASE_URL or PLEX_TOKEN in environment (.env).")
        st.stop()

    runner = _open_runner(plex)
    if runner:
        _run_active_batch(runner)
        _render_unfinished_batches(runner)

    try:
        sections = plex.get_sections()
    except Exception as e:
        sections = []
        st.warning(f"Could not list library sections: {e}")

    libraries = {
        "Movies": {
            "prefix": "movie",
            "section_type": "movie",
            "type_id": "1",
            "fallback_section_id": "1",
            "empty_message": "No movies found for current filters.",
        },
        "TV Shows": {
            "prefix": "show",
            "section_type": "show",
            "type_id": "2",
            "fallback_section_id": "2",
            "empty_message": "No shows found for current filters.",
        },
        "Music": {
            "prefix": "music",
            "section_type": "artist",
            "type_id": "9",
            "fallback_section_id": "",
            "empty_message": "No albums found for current filters.",
        },
    }
    if st.session_state.get("active_library_tab") not in libraries:
        st.session_state["active_library_tab"] = "Movies"
    selected = st.segmented_control(
        "Library",
        list(libraries),
        key="active_library_tab",
        label_visibility="collapsed",
        width="stretch",
        required=True,
    )
    if selected not in libraries:
        selected = "Movies"
    waiting = _render_library_tab(
        plex, runner, sections, label=selected, **libraries[selected]
    )
    if runner:
        _render_recent_changes(runner)
    _fill_posters(plex, waiting)


def _render_library_tab(
    plex: PlexAPI,
    runner: Optional[BatchRunner],
    sections: List[dict],
    *,
    prefix: str,
    label: str,
    section_type: str,
    type_id: str,
    fallback_section_id: str,
    empty_message: str,
) -> List[PosterSlot]:
    cfg = _controls(prefix, sections=sections, section_type=section_type)
    section_id = cfg["section_id"] or fallback_section_id
    if not section_id:
        st.info(empty_message)
        return []
    _drop_selection_from_other_library(prefix, section_id)

    start = (int(cfg["page"]) - 1) * int(cfg["page_size"])
    try:
        items, total = _cached_fetch(
            plex.base_url,
            plex.token,
            section_id,
            type_id,
            start,
            int(cfg["page_size"]),
            cfg["sort"],
            cfg["year"] or "",
        )
    except Exception as e:
        st.error(f"Failed to fetch items for section {section_id}: {e}")
        items, total = [], 0

    title_filter = (cfg["title"] or "").strip().lower()
    if title_filter:
        items = [i for i in items if _matches_title(i, title_filter)]

    total_pages = max(1, (total + int(cfg["page_size"]) - 1) // int(cfg["page_size"]))
    page_key = f"{prefix}_page"
    _inject_fixed_pager(prefix, label, int(cfg["page"]), int(total_pages))
    _handle_query_nav(prefix, page_key, int(total_pages))
    _nav(prefix, "top", cfg, total_pages, total, page_key)

    waiting: List[PosterSlot] = []
    if items:
        waiting = _render_items(
            plex,
            runner,
            items,
            library=_library_title(sections, section_id) or label,
            type_id=type_id,
            select_key=f"{prefix}_selected",
            key_prefix=prefix,
            show_images=cfg["show_images"],
            lock_added=cfg["lock"],
            section_id=section_id,
            sort=cfg["sort"],
            year=cfg["year"] or "",
            title_filter=title_filter,
            page_size=int(cfg["page_size"]),
        )
    else:
        st.info(empty_message)

    _nav(prefix, "bottom", cfg, total_pages, total, page_key)
    return waiting


if __name__ == "__main__":
    main()
