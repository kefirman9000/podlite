"""SQLite storage. Used from the UI thread only; workers return plain data."""
import os
import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS podcasts (
    id INTEGER PRIMARY KEY,
    feed_url TEXT UNIQUE NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    author TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    link TEXT NOT NULL DEFAULT '',
    itunes_id TEXT NOT NULL DEFAULT '',
    genres TEXT NOT NULL DEFAULT '',      -- "id:name|id:name"
    etag TEXT NOT NULL DEFAULT '',
    last_modified TEXT NOT NULL DEFAULT '',
    last_refresh REAL NOT NULL DEFAULT 0,
    added REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS episodes (
    id INTEGER PRIMARY KEY,
    podcast_id INTEGER NOT NULL REFERENCES podcasts(id) ON DELETE CASCADE,
    guid TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    pub_ts REAL NOT NULL DEFAULT 0,
    duration INTEGER NOT NULL DEFAULT 0,
    audio_url TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    link TEXT NOT NULL DEFAULT '',
    position REAL NOT NULL DEFAULT 0,
    played INTEGER NOT NULL DEFAULT 0,
    UNIQUE(podcast_id, guid)
);
CREATE INDEX IF NOT EXISTS ix_ep_pod_date ON episodes(podcast_id, pub_ts DESC);
CREATE INDEX IF NOT EXISTS ix_ep_date ON episodes(pub_ts DESC);
CREATE TABLE IF NOT EXISTS playlists (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    builtin INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS playlist_items (
    playlist_id INTEGER NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
    episode_id INTEGER NOT NULL REFERENCES episodes(id) ON DELETE CASCADE,
    pos REAL NOT NULL,
    PRIMARY KEY (playlist_id, episode_id)
);
CREATE TABLE IF NOT EXISTS radio_favs (
    uuid TEXT PRIMARY KEY, name TEXT NOT NULL, url TEXT NOT NULL, tags TEXT NOT NULL DEFAULT '',
    country TEXT NOT NULL DEFAULT '', codec TEXT NOT NULL DEFAULT '', bitrate INTEGER NOT NULL DEFAULT 0,
    homepage TEXT NOT NULL DEFAULT '', added REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

UP_NEXT_ID = 1

DEFAULTS = {
    "mpv_path": "",
    "country": "us",
    "autoplay": "1",
    "remove_played_from_up_next": "1",
    "skip_back": "15",
    "skip_forward": "30",
    "speed": "1.0",
    "volume": "100",
    "episodes_per_feed": "300",
    "video": "1",
    "night_owl_from": "22:00",
    "night_owl_to": "07:00",
    "download_ahead": "2",
    "download_wifi_only": "1",
}


def default_data_dir():
    if os.name == "nt":
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
        return os.path.join(base, "PodLite")
    base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return os.path.join(base, "podlite")


class DB:
    def __init__(self, path=None):
        if path is None:
            d = default_data_dir()
            os.makedirs(d, exist_ok=True)
            path = os.path.join(d, "podlite.db")
        self.path = path
        self.c = sqlite3.connect(path)
        self.c.row_factory = sqlite3.Row
        self.c.execute("PRAGMA foreign_keys=ON")
        self.c.execute("PRAGMA journal_mode=WAL")
        self.c.executescript(SCHEMA)
        cols = {r[1] for r in self.c.execute("PRAGMA table_info(episodes)")}
        if "media" not in cols:
            self.c.execute("ALTER TABLE episodes ADD COLUMN media TEXT NOT NULL DEFAULT ''")
        if not self.c.execute("SELECT 1 FROM playlists WHERE id=?", (UP_NEXT_ID,)).fetchone():
            self.c.execute("INSERT INTO playlists(id,name,builtin) VALUES(?,?,1)", (UP_NEXT_ID, "Up Next"))
        self.c.commit()

    # ---------- settings ----------
    def get(self, key):
        r = self.c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return r[0] if r else DEFAULTS.get(key, "")

    def set(self, key, value):
        self.c.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (key, str(value)))
        self.c.commit()

    # ---------- podcasts ----------
    def podcasts(self):
        return self.c.execute(
            """SELECT p.*, (SELECT COUNT(*) FROM episodes e WHERE e.podcast_id=p.id AND e.played=0) AS unplayed
               FROM podcasts p ORDER BY lower(p.title)""").fetchall()

    def podcast(self, pid):
        return self.c.execute("SELECT * FROM podcasts WHERE id=?", (pid,)).fetchone()

    def podcast_by_feed(self, feed_url):
        return self.c.execute("SELECT * FROM podcasts WHERE feed_url=?", (feed_url,)).fetchone()

    def followed_keys(self):
        rows = self.c.execute("SELECT feed_url, itunes_id FROM podcasts").fetchall()
        return {r[0] for r in rows}, {r[1] for r in rows if r[1]}

    def add_podcast(self, feed_url, title="", author="", itunes_id="", genres=""):
        self.c.execute(
            """INSERT OR IGNORE INTO podcasts(feed_url,title,author,itunes_id,genres,added)
               VALUES(?,?,?,?,?,?)""", (feed_url, title, author, str(itunes_id or ""), genres, time.time()))
        self.c.commit()
        return self.podcast_by_feed(feed_url)["id"]

    def remove_podcast(self, pid):
        self.c.execute("DELETE FROM podcasts WHERE id=?", (pid,))
        self.c.commit()

    def store_feed(self, pid, feed, etag="", last_modified="", max_eps=300):
        """feed: dict from feeds.parse_feed. Returns number of new episodes."""
        cur = self.podcast(pid)
        self.c.execute(
            """UPDATE podcasts SET title=?, author=?, description=?, link=?, genres=CASE WHEN genres='' THEN ? ELSE genres END,
               etag=?, last_modified=?, last_refresh=? WHERE id=?""",
            (feed["title"] or cur["title"], feed["author"] or cur["author"], feed["description"], feed["link"],
             feed.get("genres", ""), etag, last_modified, time.time(), pid))
        new = 0
        for ep in feed["episodes"][:max_eps]:
            r = self.c.execute(
                """INSERT OR IGNORE INTO episodes(podcast_id,guid,title,pub_ts,duration,audio_url,description,link,media)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (pid, ep["guid"], ep["title"], ep["pub_ts"], ep["duration"], ep["audio_url"],
                 ep["description"], ep["link"], ep.get("media", "")))
            if r.rowcount:
                new += 1
            else:
                self.c.execute(
                    """UPDATE episodes SET title=?, audio_url=?, duration=CASE WHEN ?>0 THEN ? ELSE duration END,
                       description=?, media=? WHERE podcast_id=? AND guid=?""",
                    (ep["title"], ep["audio_url"], ep["duration"], ep["duration"], ep["description"],
                     ep.get("media", ""), pid, ep["guid"]))
        self.c.commit()
        return new

    def touch_refresh(self, pid):
        self.c.execute("UPDATE podcasts SET last_refresh=? WHERE id=?", (time.time(), pid))
        self.c.commit()

    # ---------- episodes ----------
    _EP_COLS = """e.id, e.podcast_id, e.title, e.pub_ts, e.duration, e.audio_url, e.position, e.played,
                  e.description, e.link, e.media, p.title AS podcast_title"""

    def episodes_for(self, pid, limit=1000):
        return self.c.execute(
            f"SELECT {self._EP_COLS} FROM episodes e JOIN podcasts p ON p.id=e.podcast_id "
            "WHERE e.podcast_id=? ORDER BY e.pub_ts DESC LIMIT ?", (pid, limit)).fetchall()

    def new_episodes(self, limit=200):
        return self.c.execute(
            f"SELECT {self._EP_COLS} FROM episodes e JOIN podcasts p ON p.id=e.podcast_id "
            "WHERE e.played=0 ORDER BY e.pub_ts DESC LIMIT ?", (limit,)).fetchall()

    def in_progress(self, limit=100):
        return self.c.execute(
            f"SELECT {self._EP_COLS} FROM episodes e JOIN podcasts p ON p.id=e.podcast_id "
            "WHERE e.played=0 AND e.position>5 ORDER BY e.pub_ts DESC LIMIT ?", (limit,)).fetchall()

    def episode(self, eid):
        return self.c.execute(
            f"SELECT {self._EP_COLS} FROM episodes e JOIN podcasts p ON p.id=e.podcast_id WHERE e.id=?",
            (eid,)).fetchone()

    def search_library(self, text, limit=200):
        q = f"%{text}%"
        return self.c.execute(
            f"SELECT {self._EP_COLS} FROM episodes e JOIN podcasts p ON p.id=e.podcast_id "
            "WHERE e.title LIKE ? OR p.title LIKE ? ORDER BY e.pub_ts DESC LIMIT ?", (q, q, limit)).fetchall()

    def save_position(self, eid, pos, duration=None):
        if duration:
            self.c.execute("UPDATE episodes SET position=?, duration=CASE WHEN duration=0 THEN ? ELSE duration END WHERE id=?",
                           (pos, int(duration), eid))
        else:
            self.c.execute("UPDATE episodes SET position=? WHERE id=?", (pos, eid))
        self.c.commit()

    def set_played(self, eid, played=True):
        self.c.execute("UPDATE episodes SET played=?, position=0 WHERE id=?", (1 if played else 0, eid))
        self.c.commit()

    def mark_all_played(self, pid):
        self.c.execute("UPDATE episodes SET played=1, position=0 WHERE podcast_id=?", (pid,))
        self.c.commit()

    # ---------- playlists ----------
    def playlists(self):
        return self.c.execute(
            """SELECT pl.*, (SELECT COUNT(*) FROM playlist_items i WHERE i.playlist_id=pl.id) AS n
               FROM playlists pl ORDER BY pl.builtin DESC, lower(pl.name)""").fetchall()

    def playlist(self, plid):
        return self.c.execute("SELECT * FROM playlists WHERE id=?", (plid,)).fetchone()

    def create_playlist(self, name):
        cur = self.c.execute("INSERT INTO playlists(name) VALUES(?)", (name,))
        self.c.commit()
        return cur.lastrowid

    def rename_playlist(self, plid, name):
        self.c.execute("UPDATE playlists SET name=? WHERE id=? AND builtin=0", (name, plid))
        self.c.commit()

    def delete_playlist(self, plid):
        self.c.execute("DELETE FROM playlists WHERE id=? AND builtin=0", (plid,))
        self.c.commit()

    def playlist_episodes(self, plid):
        return self.c.execute(
            f"SELECT {self._EP_COLS} FROM playlist_items i JOIN episodes e ON e.id=i.episode_id "
            "JOIN podcasts p ON p.id=e.podcast_id WHERE i.playlist_id=? ORDER BY i.pos", (plid,)).fetchall()

    def add_to_playlist(self, plid, eids, front=False):
        if front:
            r = self.c.execute("SELECT MIN(pos) FROM playlist_items WHERE playlist_id=?", (plid,)).fetchone()
            base = (r[0] if r[0] is not None else 0) - len(eids) - 1
        else:
            r = self.c.execute("SELECT MAX(pos) FROM playlist_items WHERE playlist_id=?", (plid,)).fetchone()
            base = r[0] if r[0] is not None else 0
        for i, eid in enumerate(eids, 1):
            # re-adding moves the item
            self.c.execute("DELETE FROM playlist_items WHERE playlist_id=? AND episode_id=?", (plid, eid))
            self.c.execute("INSERT INTO playlist_items(playlist_id,episode_id,pos) VALUES(?,?,?)", (plid, eid, base + i))
        self.c.commit()

    def remove_from_playlist(self, plid, eids):
        self.c.executemany("DELETE FROM playlist_items WHERE playlist_id=? AND episode_id=?", [(plid, e) for e in eids])
        self.c.commit()

    def clear_playlist(self, plid):
        self.c.execute("DELETE FROM playlist_items WHERE playlist_id=?", (plid,))
        self.c.commit()

    def move_in_playlist(self, plid, eid, delta):
        ids = [r[0] for r in self.c.execute(
            "SELECT episode_id FROM playlist_items WHERE playlist_id=? ORDER BY pos", (plid,))]
        if eid not in ids:
            return
        i = ids.index(eid)
        j = max(0, min(len(ids) - 1, i + delta))
        if i == j:
            return
        ids.insert(j, ids.pop(i))
        self.c.executemany("UPDATE playlist_items SET pos=? WHERE playlist_id=? AND episode_id=?",
                           [(n, plid, e) for n, e in enumerate(ids)])
        self.c.commit()

    def next_in_playlist(self, plid, after_eid):
        ids = [r[0] for r in self.c.execute(
            "SELECT episode_id FROM playlist_items WHERE playlist_id=? ORDER BY pos", (plid,))]
        if not ids:
            return None
        if after_eid in ids:
            i = ids.index(after_eid)
            return ids[i + 1] if i + 1 < len(ids) else None
        return ids[0]

    # ---------- radio ----------
    def radio_favs(self):
        return [dict(r) for r in self.c.execute("SELECT * FROM radio_favs ORDER BY lower(name)")]

    def radio_fav_ids(self):
        return {r[0] for r in self.c.execute("SELECT uuid FROM radio_favs")}

    def add_radio_fav(self, st):
        self.c.execute("""INSERT OR REPLACE INTO radio_favs(uuid,name,url,tags,country,codec,bitrate,homepage,added)
                          VALUES(?,?,?,?,?,?,?,?,?)""", (st["uuid"], st["name"], st["url"], st.get("tags", ""),
                       st.get("country", ""), st.get("codec", ""), st.get("bitrate", 0), st.get("homepage", ""),
                       time.time()))
        self.c.commit()

    def remove_radio_fav(self, uuid):
        self.c.execute("DELETE FROM radio_favs WHERE uuid=?", (uuid,))
        self.c.commit()

    def close(self):
        try:
            self.c.commit()
            self.c.close()
        except Exception:
            pass
