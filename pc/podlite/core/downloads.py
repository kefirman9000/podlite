"""Save the episode that's playing plus the next few in Up Next, so a dropped connection overnight
doesn't stop playback. Files live in <data dir>/downloads and are deleted once they're no longer
coming up. One download at a time, on a background thread. Same rules as Downloads.kt on Android.

Setting: download_ahead (0 = off).
"""
import os
import threading
import urllib.request

from .db import UP_NEXT_ID
from .net import UA

MAX_BYTES = 2_000_000_000


class Downloads:
    def __init__(self, db, data_dir, log=None, on_saved=None):
        self.db = db                 # only used from the UI thread (sqlite connection)
        self.dir = os.path.join(data_dir, "downloads")
        os.makedirs(self.dir, exist_ok=True)
        self.log = log
        self.on_saved = on_saved     # called from the worker thread with the episode id
        self._lock = threading.Lock()
        self._wanted = []            # [(eid, url)] in download order
        self._keep = set()
        self._wake = threading.Event()
        threading.Thread(target=self._loop, name="downloads", daemon=True).start()

    def path(self, eid):
        return os.path.join(self.dir, f"{eid}.media")

    def local(self, eid):
        p = self.path(eid)
        return p if os.path.isfile(p) and os.path.getsize(p) > 0 else None

    def source(self, ep):
        """What to hand the player: the saved file if there is one, else the stream URL."""
        return self.local(ep["id"]) or ep["audio_url"]

    def sync(self, current_id):
        """Work out what should be saved and fetch/delete to match. Call on the UI thread."""
        try:
            ahead = max(0, min(10, int(self.db.get("download_ahead") or 0)))
        except ValueError:
            ahead = 2
        want = []
        if ahead:
            ids = ([current_id] if current_id else [])
            for e in self.db.playlist_episodes(UP_NEXT_ID):
                if len(ids) >= ahead + (1 if current_id else 0):
                    break
                if not e["played"] and e["id"] != current_id:
                    ids.append(e["id"])
            for eid in ids:
                ep = self.db.episode(eid)
                if ep and str(ep["audio_url"]).startswith("http"):
                    want.append((eid, ep["audio_url"]))
        with self._lock:
            self._wanted = want
            self._keep = {e for e, _ in want} | ({current_id} if current_id else set())
        self._wake.set()

    # ---------- worker ----------
    def _still_wanted(self, eid):
        with self._lock:
            return any(e == eid for e, _ in self._wanted)

    def _loop(self):
        while True:
            self._wake.wait()
            self._wake.clear()
            try:
                self._work()
            except Exception as e:  # never let the worker die
                self._log("warning", "downloads: %r", e)

    def _work(self):
        with self._lock:
            keep, wanted = set(self._keep), list(self._wanted)
        for name in os.listdir(self.dir):
            stem = name.split(".")[0]
            if not stem.isdigit() or int(stem) not in keep:
                try:
                    os.remove(os.path.join(self.dir, name))
                except OSError:
                    pass       # e.g. the player still has it open on Windows; try again next time
        for eid, url in wanted:
            if self._wake.is_set():
                return         # the queue changed; start over with the new list
            if self.local(eid) or not self._still_wanted(eid):
                continue
            try:
                if self._fetch(eid, url):
                    self._log("info", "saved #%s for offline", eid)
                    if self.on_saved:
                        self.on_saved(eid)
            except Exception as e:
                self._log("warning", "download #%s failed: %r", eid, e)
                try:
                    os.remove(os.path.join(self.dir, f"{eid}.part"))
                except OSError:
                    pass

    def _fetch(self, eid, url):
        part = os.path.join(self.dir, f"{eid}.part")
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=60) as r:
            size = int(r.headers.get("Content-Length") or 0)
            if size > MAX_BYTES:
                raise ValueError("too large")
            total = 0
            with open(part, "wb") as f:
                while True:
                    chunk = r.read(256 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
                    total += len(chunk)
                    if total > MAX_BYTES:
                        raise ValueError("too large")
                    if not self._still_wanted(eid):
                        break
        if not self._still_wanted(eid):
            os.remove(part)
            return False
        os.replace(part, self.path(eid))
        return True

    def _log(self, level, *a):
        if self.log:
            getattr(self.log, level)(*a)
