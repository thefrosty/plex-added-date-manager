import os
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Tuple

import requests
from requests import Session
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from dotenv import load_dotenv

load_dotenv()

ADDED_AT_FIELD = "addedAt"
MAX_IDS_PER_WRITE = 50
MAX_RETRIES = 3
TOKEN_HEADER = "X-Plex-Token"


@dataclass(frozen=True)
class AddedDate:
    """What Plex currently stores for one item's added date."""

    title: str
    added_at: Optional[int]
    locked: bool
    section_id: Optional[str]


def require_id(value: object, name: str) -> str:
    """Return value as a numeric id, or raise ValueError.

    Plex edits every item that matches the filters on a write, and the item id is
    one of those filters. A blank or malformed id must never reach it.
    """
    text = str(value).strip()
    if not (text.isascii() and text.isdigit()):
        raise ValueError(f"{name} must be a number, got {value!r}")
    return text


def item_title(item: dict) -> str:
    """Return the title shown for an item, with the artist in front of an album."""
    title = item.get("title") or "Unknown"
    artist = item.get("parentTitle")
    return f"{artist} — {title}" if artist else title


class PlexSession(Session):
    """A session that never carries the token to another host on a redirect.

    Requests does this for the Authorization header only.
    """

    def rebuild_auth(self, prepared_request, response):
        super().rebuild_auth(prepared_request, response)
        if self.should_strip_auth(response.request.url, prepared_request.url):
            prepared_request.headers.pop(TOKEN_HEADER, None)


class PlexAPI:
    def __init__(
        self,
        base_url: Optional[str] = None,
        token: Optional[str] = None,
        *,
        max_retries: int = MAX_RETRIES,
    ):
        if base_url is None:
            base_url = os.environ.get("PLEX_BASE_URL")
        if token is None:
            token = os.environ.get("PLEX_TOKEN")
        self.base_url = (base_url or "").rstrip("/")
        self.token = token or ""
        self.movie_section_id = os.environ.get("PLEX_MOVIE_SECTION_ID", "1")
        self.tv_section_id = os.environ.get("PLEX_TV_SECTION_ID", "2")
        self.music_section_id = os.environ.get("PLEX_MUSIC_SECTION_ID", "")
        self.session = self._build_session(max_retries)

    def _build_session(self, max_retries: int) -> Session:
        s = PlexSession()
        verify_ssl = os.environ.get("PLEX_VERIFY_SSL")
        if verify_ssl == "False":
            # Disable SSL verification (useful for self-signed local certificates)
            s.verify = False

            # Optional: Suppress insecure request warnings if verify=False
            import urllib3

            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

        retry = Retry(
            total=max_retries,
            backoff_factor=0.5,
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods={"GET", "PUT"},
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry)
        s.mount("http://", adapter)
        s.mount("https://", adapter)
        return s

    def _get_headers(self) -> Dict[str, str]:
        return {
            TOKEN_HEADER: self.token,
            "Accept": "application/json",
        }

    # --- Fetching ---
    def fetch_items(
        self,
        section_id: str,
        type_id: str,
        *,
        start: int = 0,
        size: int = 100,
        sort: str = "addedAt:desc",
        filters: Optional[Dict[str, str]] = None,
    ) -> Tuple[List[dict], int]:
        """Fetch items from a library section with pagination.

        Returns (items, total_size).
        """
        section_id = require_id(section_id, "Section ID")
        url = f"{self.base_url}/library/sections/{section_id}/all"
        params: Dict[str, str] = {
            "type": str(type_id),
            "sort": sort,
            "X-Plex-Container-Start": str(start),
            "X-Plex-Container-Size": str(size),
        }
        if filters:
            params.update(
                {k: str(v) for k, v in filters.items() if v not in (None, "")}
            )

        response = self.session.get(
            url, headers=self._get_headers(), params=params, timeout=30
        )
        response.raise_for_status()
        container = response.json().get("MediaContainer", {})
        items = container.get("Metadata", []) or []
        total = container.get("totalSize")
        if total is None:
            # Fallbacks used by Plex in some builds
            total = container.get("size", len(items))
        return items, int(total)

    # Backwards compatibility helpers
    def get_all_movies(self):
        # default first page only to avoid massive payloads
        items, _total = self.fetch_items(self.movie_section_id, "1", start=0, size=100)
        return items

    def fetch_seasons(self, section_id: str):
        # In Plex, type=2 is "show" (series). Keep prior behavior.
        items, _total = self.fetch_items(section_id, "2", start=0, size=100)
        return items

    def get_added_dates(self, item_ids: Iterable[str]) -> Dict[str, AddedDate]:
        """Return the stored added date and lock for each item Plex still has."""
        ids = [require_id(item_id, "Item ID") for item_id in item_ids]
        if not ids:
            return {}
        response = self.session.get(
            f"{self.base_url}/library/metadata/{','.join(ids)}",
            headers=self._get_headers(),
            params={
                "X-Plex-Container-Start": "0",
                "X-Plex-Container-Size": str(len(ids)),
            },
            timeout=30,
        )
        if response.status_code == requests.codes.not_found:
            if len(ids) == 1:
                return {}
            # One missing item must not hide the others.
            return {
                key: value
                for item_id in ids
                for key, value in self.get_added_dates([item_id]).items()
            }
        response.raise_for_status()
        container = response.json().get("MediaContainer", {})
        found: Dict[str, AddedDate] = {}
        for item in container.get("Metadata", []) or []:
            section_id = item.get("librarySectionID", container.get("librarySectionID"))
            added_at = item.get(ADDED_AT_FIELD)
            found[str(item.get("ratingKey"))] = AddedDate(
                title=item_title(item),
                added_at=int(added_at) if added_at else None,
                locked=any(
                    field.get("name") == ADDED_AT_FIELD
                    and str(field.get("locked")).lower() in ("1", "true")
                    for field in item.get("Field", []) or []
                ),
                section_id=str(section_id) if section_id else None,
            )
        return found

    def get_server_id(self) -> str:
        """Return the id that stays the same when the server's address changes."""
        response = self.session.get(
            f"{self.base_url}/identity", headers=self._get_headers(), timeout=30
        )
        response.raise_for_status()
        container = response.json().get("MediaContainer", {})
        return str(container.get("machineIdentifier") or self.base_url)

    # --- Update ---
    def update_added_dates(
        self,
        section_id: str,
        item_ids: Iterable[str],
        type_id: str,
        new_date_unix: int,
        *,
        lock: bool = True,
    ) -> None:
        """Set one added date on a group of items with a single request."""
        ids = [require_id(item_id, "Item ID") for item_id in item_ids]
        if not ids:
            raise ValueError("At least one item ID is required")
        if len(ids) > MAX_IDS_PER_WRITE:
            raise ValueError(f"At most {MAX_IDS_PER_WRITE} items fit in one write")
        section_id = require_id(section_id, "Section ID")
        response = self.session.put(
            f"{self.base_url}/library/sections/{section_id}/all",
            params={
                "type": require_id(type_id, "Type ID"),
                "id": ",".join(ids),
                f"{ADDED_AT_FIELD}.value": str(int(new_date_unix)),
                f"{ADDED_AT_FIELD}.locked": "1" if lock else "0",
            },
            headers=self._get_headers(),
            timeout=30,
        )
        response.raise_for_status()

    # --- Images ---
    def get_image(self, path: str) -> bytes:
        """Return an image stored on the Plex server."""
        if not path.startswith("/"):
            raise ValueError(f"Not a path on the Plex server: {path!r}")
        response = self.session.get(
            f"{self.base_url}{path}", headers=self._get_headers(), timeout=10
        )
        response.raise_for_status()
        return response.content

    # --- Sections ---
    def get_sections(self) -> List[dict]:
        """Return available library sections (key, title, type)."""
        url = f"{self.base_url}/library/sections"
        resp = self.session.get(url, headers=self._get_headers(), timeout=30)
        resp.raise_for_status()
        container = resp.json().get("MediaContainer", {})
        dirs = container.get("Directory", []) or []
        # Normalize fields
        out: List[dict] = []
        for d in dirs:
            out.append(
                {
                    "key": str(d.get("key")),
                    "title": d.get("title") or d.get("title1") or "Section",
                    "type": d.get("type"),  # e.g., 'movie', 'show', 'artist', etc.
                }
            )
        return out
