"""A small Plex server for tests.

It follows the documented behavior of PUT /library/sections/{id}/all: the write
applies to every item that matches the filters, and the item id is only a filter.
"""

import io
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import NamedTuple
from urllib.parse import parse_qsl, urlsplit

from PIL import Image

ALBUM = "9"
MOVIE = "1"
SHOW = "2"

MOVIES_4K_SECTION = "3"
MOVIES_SECTION = "1"
MUSIC_SECTION = "9"
SHOWS_SECTION = "2"

FIRST_ADDED_AT = 1_600_000_000


POSTER_SIZE = (1000, 1500)


def poster():
    data = io.BytesIO()
    Image.new("RGB", POSTER_SIZE, "navy").save(data, format="PNG")
    return data.getvalue()


class Request(NamedTuple):
    method: str
    path: str
    query: dict
    token: str


class FakePlex:
    def __init__(self):
        self.failures = {}  # HTTP method -> status code to answer with
        self.images = {}  # path -> bytes
        self.items = {}
        self.redirect_to = None  # base URL of another host
        self.requests = []
        self.sections = [
            (MOVIES_SECTION, "Movies", "movie"),
            (SHOWS_SECTION, "TV", "show"),
            (MOVIES_4K_SECTION, "4K Movies", "movie"),
            (MUSIC_SECTION, "Music", "artist"),
        ]
        for key in range(100, 155):
            self.add(MOVIES_SECTION, MOVIE, key, f"Movie {key}")
        for key in range(300, 330):
            self.add(MOVIES_4K_SECTION, MOVIE, key, f"4K Movie {key}")
        for key in range(500, 505):
            self.add(SHOWS_SECTION, SHOW, key, f"Show {key}")
        for key in range(900, 906):
            artist = "HARDY" if key < 903 else "Joe Diffie"
            self.add(MUSIC_SECTION, ALBUM, key, f"Album {key}", parentTitle=artist)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()

    def add(self, section, type_id, key, title, **extra):
        self.items[str(key)] = {
            "ratingKey": str(key),
            "title": title,
            "addedAt": FIRST_ADDED_AT + key * 3600 + 1234,
            "section": section,
            "type_id": type_id,
            "locked": False,
            **extra,
        }

    def add_poster(self, key, data=None):
        path = f"/library/metadata/{key}/thumb/1"
        self.items[str(key)]["thumb"] = path
        self.images[path] = poster() if data is None else data
        return path

    @property
    def writes(self):
        return [r for r in self.requests if r.method == "PUT"]

    def written_ids(self):
        return [key for r in self.writes for key in r.query["id"].split(",")]

    def dates(self):
        return {key: (i["addedAt"], i["locked"]) for key, i in self.items.items()}

    def _public(self, item, detailed=False):
        hidden = ("section", "type_id", "locked")
        shown = {k: v for k, v in item.items() if k not in hidden}
        if detailed:
            shown["librarySectionID"] = int(item["section"])
            if item["locked"]:
                shown["Field"] = [{"name": "addedAt", "locked": True}]
        return shown

    def _answer(self, request):
        parts = request.path.strip("/").split("/")
        query = request.query
        if parts == ["identity"]:
            return 200, {"machineIdentifier": "fake-server"}
        if parts == ["library", "sections"]:
            return 200, {
                "Directory": [
                    {"key": key, "title": title, "type": kind}
                    for key, title, kind in self.sections
                ]
            }
        if parts[:2] == ["library", "metadata"]:
            found = [self.items[k] for k in parts[2].split(",") if k in self.items]
            if not found:
                return 404, {}
            return 200, {"Metadata": [self._public(i, detailed=True) for i in found]}
        if parts[:2] == ["library", "sections"] and parts[3:] == ["all"]:
            matches = [
                i
                for i in self.items.values()
                if i["section"] == parts[2] and i["type_id"] == query.get("type")
            ]
            if request.method == "PUT":
                if query.get("id"):
                    ids = query["id"].split(",")
                    matches = [i for i in matches if i["ratingKey"] in ids]
                for item in matches:
                    item["addedAt"] = int(query["addedAt.value"])
                    if "addedAt.locked" in query:
                        item["locked"] = query["addedAt.locked"] == "1"
                return 200, {}
            if "year" in query:
                matches = [i for i in matches if str(i.get("year")) == query["year"]]
            matches.sort(key=lambda i: (i["addedAt"], i["ratingKey"]), reverse=True)
            start = int(query["X-Plex-Container-Start"])
            size = int(query["X-Plex-Container-Size"])
            page = [self._public(i) for i in matches[start : start + size]]
            return 200, {"totalSize": len(matches), "Metadata": page}
        return 404, {}

    def _handler(plex):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _handle(self):
                url = urlsplit(self.path)
                query = dict(parse_qsl(url.query, keep_blank_values=True))
                token = self.headers.get("X-Plex-Token")
                request = Request(self.command, url.path, query, token)
                plex.requests.append(request)
                if plex.redirect_to:
                    self.send_response(302)
                    self.send_header("Location", plex.redirect_to + self.path)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if url.path in plex.images:
                    self._reply(200, "image/png", plex.images[url.path])
                    return
                status = plex.failures.get(self.command)
                container = {}
                if status is None:
                    status, container = plex._answer(request)
                body = json.dumps({"MediaContainer": container}).encode()
                self._reply(status, "application/json", body)

            def _reply(self, status, content_type, body):
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_PUT = _handle

        return Handler
