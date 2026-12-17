"""Internet radio via the free, community-run Radio Browser directory (radio-browser.info, no key)."""
import json
import threading
import urllib.parse

from . import net

SERVERS = ["https://all.api.radio-browser.info", "https://de1.api.radio-browser.info",
           "https://nl1.api.radio-browser.info", "https://fi1.api.radio-browser.info"]
TAGS = ["Popular", "Favorites", "news", "talk", "pop", "rock", "jazz", "classical", "electronic", "hip hop",
        "country", "chillout", "lofi", "ambient", "80s", "oldies", "dance", "sports", "comedy", "christian"]


def _get(path, params=None):
    q = ("?" + urllib.parse.urlencode(params)) if params else ""
    last = None
    for base in SERVERS:
        try:
            data, _, _ = net.fetch(base + path + q, timeout=15)
            return json.loads(data.decode("utf-8", "replace"))
        except Exception as e:  # try the next mirror
            last = e
    raise last


def _station(d):
    return {
        "uuid": d.get("stationuuid", ""),
        "name": (d.get("name") or "").strip() or "(unnamed)",
        "url": d.get("url_resolved") or d.get("url") or "",
        "tags": ", ".join(t for t in (d.get("tags") or "").split(",")[:4] if t),
        "country": d.get("countrycode") or d.get("country") or "",
        "codec": d.get("codec") or "",
        "bitrate": int(d.get("bitrate") or 0),
        "homepage": d.get("homepage") or "",
    }


def _list(rows):
    seen, out = set(), []
    for d in rows:
        st = _station(d)
        if st["url"] and st["uuid"] not in seen:
            seen.add(st["uuid"])
            out.append(st)
    return out


BASE = {"hidebroken": "true", "order": "clickcount", "reverse": "true", "limit": 100}


def top(limit=100):
    return _list(_get(f"/json/stations/topclick/{limit}", {"hidebroken": "true"}))


def by_tag(tag, limit=100):
    return _list(_get("/json/stations/search", dict(BASE, tag=tag, tagExact="false", limit=limit)))


def search(text, limit=100):
    by_name = _get("/json/stations/search", dict(BASE, name=text, limit=limit))
    if len(by_name) < 20:  # also match genre tags, e.g. "jazz"
        by_name += _get("/json/stations/search", dict(BASE, tag=text, limit=limit))
    return _list(by_name)


def count_click(uuid):
    """Radio Browser asks clients to report plays; fire and forget."""
    def run():
        try:
            _get(f"/json/url/{uuid}")
        except Exception:
            pass
    threading.Thread(target=run, daemon=True).start()
