"""Top-podcast charts per genre, cached on disk and refreshed once a day."""
import json
import os
import time

from . import directory

GENRES = [
    ("", "All podcasts"), ("1301", "Arts"), ("1321", "Business"), ("1303", "Comedy"),
    ("1304", "Education"), ("1483", "Fiction"), ("1511", "Government"), ("1512", "Health & Fitness"),
    ("1487", "History"), ("1305", "Kids & Family"), ("1502", "Leisure"), ("1310", "Music"),
    ("1489", "News"), ("1314", "Religion & Spirituality"), ("1533", "Science"),
    ("1324", "Society & Culture"), ("1545", "Sports"), ("1318", "Technology"),
    ("1488", "True Crime"), ("1309", "TV & Film"),
]
MAX_AGE = 24 * 3600


class ChartCache:
    def __init__(self, data_dir):
        self.dir = os.path.join(data_dir, "charts")
        os.makedirs(self.dir, exist_ok=True)

    def _path(self, country, gid):
        return os.path.join(self.dir, f"{country}_{gid or 'all'}.json")

    def cached(self, country, gid):
        """Returns (results, fetched_ts) or (None, 0)."""
        try:
            with open(self._path(country, gid), encoding="utf-8") as f:
                d = json.load(f)
            return d["results"], d["ts"]
        except Exception:
            return None, 0

    def is_stale(self, country, gid):
        _, ts = self.cached(country, gid)
        return time.time() - ts > MAX_AGE

    def fetch(self, country, gid, n=50):
        """Network call — run in a worker thread. Writes the cache and returns results."""
        res = directory.top(country, gid or None, n)
        tmp = self._path(country, gid) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"ts": time.time(), "results": res}, f)
        os.replace(tmp, self._path(country, gid))
        return res

    def get(self, country, gid, force=False):
        """Worker-thread helper: cached if fresh, otherwise fetch (falling back to stale cache)."""
        res, ts = self.cached(country, gid)
        if res is not None and not force and time.time() - ts <= MAX_AGE:
            return res, ts
        try:
            return self.fetch(country, gid), time.time()
        except Exception:
            if res is not None:
                return res, ts
            raise
