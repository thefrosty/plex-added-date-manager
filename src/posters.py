"""Loads posters through the app, so the Plex token never reaches a browser."""

import io
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Iterable, Iterator, Optional

from PIL import Image

from plex_api import PlexAPI

DOWNLOADS_AT_ONCE = 8
MAX_CACHED_POSTERS = 1000
# Twice the width the app shows, so posters stay sharp on dense screens.
MAX_POSTER_SIZE = (220, 660)


def shrink(data: bytes) -> bytes:
    """Return a small JPEG. Raises if data is not an image."""
    with Image.open(io.BytesIO(data)) as image:
        image.thumbnail(MAX_POSTER_SIZE)
        small = io.BytesIO()
        image.convert("RGB").save(small, format="JPEG", quality=85)
    return small.getvalue()


class PosterCache:
    """Posters shared by every session, dropping the least recently used."""

    def __init__(self, max_posters: int = MAX_CACHED_POSTERS):
        self._images: OrderedDict[tuple[str, str], bytes] = OrderedDict()
        self._lock = threading.Lock()
        self._max_posters = max_posters

    def get(self, plex: PlexAPI, path: str) -> Optional[bytes]:
        key = (plex.base_url, path)
        with self._lock:
            if key in self._images:
                self._images.move_to_end(key)
            return self._images.get(key)

    def load(self, plex: PlexAPI, paths: Iterable[str]) -> Iterator[tuple[str, bytes]]:
        """Yield each poster as it arrives. One that fails to load is left out."""
        pool = ThreadPoolExecutor(max_workers=DOWNLOADS_AT_ONCE)
        try:
            jobs = {pool.submit(self._load_one, plex, path): path for path in paths}
            for job in as_completed(jobs):
                image = job.result()
                if image:
                    yield jobs[job], image
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    def _load_one(self, plex: PlexAPI, path: str) -> Optional[bytes]:
        try:
            image = shrink(plex.get_image(path))
        except (OSError, ValueError, Image.DecompressionBombError):
            # Request errors are OSErrors too. A missing poster is not worth more.
            return None
        with self._lock:
            self._images[(plex.base_url, path)] = image
            while len(self._images) > self._max_posters:
                self._images.popitem(last=False)
        return image
