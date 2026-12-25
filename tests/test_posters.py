import io

from PIL import Image

from fake_plex import POSTER_SIZE
from posters import MAX_POSTER_SIZE, PosterCache


def test_posters_are_shrunk_and_downloaded_once(server, plex):
    cache = PosterCache()
    path = server.add_poster(100)
    assert cache.get(plex, path) is None

    ((loaded_path, image),) = cache.load(plex, [path])
    assert loaded_path == path and cache.get(plex, path) == image
    width, height = Image.open(io.BytesIO(image)).size
    assert width == MAX_POSTER_SIZE[0]
    assert abs(width / height - POSTER_SIZE[0] / POSTER_SIZE[1]) < 0.01
    assert len(server.requests) == 1


def test_a_broken_poster_does_not_stop_the_others(server, plex):
    cache = PosterCache()
    good = server.add_poster(100)
    broken = server.add_poster(101, b"<html>not an image</html>")
    missing = "/library/metadata/102/thumb/1"
    loaded = dict(cache.load(plex, [broken, missing, good]))
    assert set(loaded) == {good}
    assert cache.get(plex, broken) is None


def test_cache_drops_the_least_recently_used(server, plex):
    cache = PosterCache(max_posters=2)
    first, second, third = (server.add_poster(key) for key in (100, 101, 102))
    for path in (first, second):
        list(cache.load(plex, [path]))
    cache.get(plex, first)
    list(cache.load(plex, [third]))
    assert cache.get(plex, first) and cache.get(plex, third)
    assert cache.get(plex, second) is None
