"""Playback rules: what's playing, resume points, marking played, and auto-play.

UI-agnostic: call these methods from your UI thread; forward the Player's
callbacks to on_status / on_finished on that same thread.
"""
import time

from .db import UP_NEXT_ID


class Playback:
    SAVE_EVERY = 10.0      # seconds between position saves
    DONE_FRACTION = 0.95   # treat as played when stopped past this point

    MAX_RETRIES = 8

    def __init__(self, db, player, log=None, downloads=None):
        self.db = db
        self.downloads = downloads   # core.downloads.Downloads, or None to always stream
        self.player = player
        self.log = log
        self.retries = 0
        self.last_pos = 0.0
        self._last_beat = 0.0
        self.current = None        # episode row
        self.radio = None          # station dict when playing internet radio
        self.context = None        # playlist id that auto-play advances through (None -> Up Next)
        self.status = {}
        self._last_saved = 0.0

    # ---------- control ----------
    def play(self, eid, context_playlist=None, record=True):
        if record and self.current and self.current["id"] != eid:
            self._push_history(self.current["id"], self._pos_now())
        self.save_position()
        ep = self.db.episode(eid)
        if not ep:
            return None
        self.radio = None
        self.current = ep
        self.context = context_playlist
        start = ep["position"] if not ep["played"] and ep["position"] > 5 else 0
        if ep["played"]:
            self.db.set_played(eid, False)
        speed = float(self.db.get("speed") or 1.0)
        self.player.load(self._src(ep), start=max(0, start - 3), speed=speed, video=self.video_on())
        self._last_saved = start
        self.last_pos = start
        self.retries = 0
        self._log("play #%s '%s' / '%s' from %.0fs (context %s) url=%s", eid, ep["title"],
                  ep["podcast_title"], start, context_playlist, ep["audio_url"])
        return ep

    def play_station(self, st):
        """Internet radio: a live stream, no position, no auto-play."""
        self.save_position()
        self.current = None
        self.context = None
        self.radio = st
        self.retries = 0
        self.player.load(st["url"], speed=1.0, video=False)
        self._log("radio '%s' %s", st["name"], st["url"])

    def _src(self, ep):
        return self.downloads.source(ep) if self.downloads else ep["audio_url"]

    def video_on(self):
        return self.db.get("video") != "0"

    def _log(self, *a):
        if self.log:
            self.log.info(*a)

    def resume_after_failure(self):
        """After a stream error or player restart: reload the current episode at the last good spot.
        Returns seconds the caller should wait before calling again, or None to give up."""
        if self.radio and not self.current:
            if self.retries >= self.MAX_RETRIES:
                return None
            self.retries += 1
            if self.log:
                self.log.warning("radio retry %d", self.retries)
            self.player.load(self.radio["url"], speed=1.0, video=False)
            return min(60, 5 * 2 ** (self.retries - 1))
        if not self.current:
            return None
        if self.retries >= self.MAX_RETRIES:
            if self.log:
                self.log.error("giving up on #%s after %d retries", self.current["id"], self.retries)
            return None
        self.retries += 1
        pos = max(0, self.last_pos - 5)
        if self.log:
            self.log.warning("retry %d for #%s at %.0fs", self.retries, self.current["id"], pos)
        speed = float(self.db.get("speed") or 1.0)
        self.player.load(self._src(self.current), start=pos, speed=speed, video=self.video_on())
        return min(60, 5 * 2 ** (self.retries - 1))

    def toggle(self):
        if self.radio and not self.current:
            if self.status.get("idle", True):
                self.play_station(self.radio)
            else:
                self.player.toggle_pause()
            return
        if self.current:
            if self.status.get("idle", True):
                self.play(self.current["id"], self.context)
            else:
                self.player.toggle_pause()
                self.save_position()

    def skip_back(self):
        self.player.seek_rel(-int(self.db.get("skip_back") or 15))

    def skip_forward(self):
        self.player.seek_rel(int(self.db.get("skip_forward") or 30))

    def set_speed(self, speed):
        speed = max(0.5, min(3.0, round(speed, 2)))
        self.db.set("speed", speed)
        self.player.set_speed(speed)
        return speed

    def set_volume(self, vol):
        vol = max(0, min(130, int(vol)))
        self.db.set("volume", vol)
        self.player.set_volume(vol)
        return vol

    def stop(self):
        self.save_position()
        self.player.stop()

    def next(self, mark_played=True, manual=False):
        """Skip to the next item in the current context. Returns the new episode or None.
        manual=True (the Next button): if the queue is empty, fall back to the next unplayed
        episode of the same show, and with nothing loaded, start Up Next."""
        if not self.current:
            if manual and not self.radio:
                first = self.db.next_in_playlist(UP_NEXT_ID, None)
                if first:
                    return self.play(first)
            return None
        cur = self.current["id"]
        self._push_history(cur, self._pos_now() if manual else 0)
        if mark_played:
            self._finish(cur)
        nxt = self._next_id(cur)
        if nxt is None and manual:
            nxt = self._show_next(cur)
        self._log("next on #%s -> %s%s", cur, nxt, " (manual)" if manual else "")
        if nxt:
            if manual:
                self.status = {}   # don't let play() save a resume point onto the skipped episode
            self.current = None    # already recorded in the history above
            return self.play(nxt, self.context)
        self.player.stop()
        self.current = None
        return None

    # ---------- player callbacks ----------
    def on_status(self, st):
        self.status = st
        if not self.current or st.get("idle"):
            return
        pos = st.get("pos") or 0
        if pos > 0:
            if pos > self.last_pos + 30 and self.retries:
                self.retries = 0  # playing fine again
            self.last_pos = pos
        now = time.time()
        if self.log and now - self._last_beat >= 60:
            self._last_beat = now
            self.log.debug("heartbeat #%s pos=%.0f/%.0f paused=%s buffering=%s speed=%s",
                           self.current["id"], pos, st.get("dur") or 0, st.get("paused"),
                           st.get("buffering"), st.get("speed"))
        if abs(pos - self._last_saved) >= self.SAVE_EVERY:
            self.db.save_position(self.current["id"], pos, st.get("dur"))
            self._last_saved = pos

    def on_finished(self):
        if self.radio and not self.current:
            if self.log:
                self.log.warning("radio stream ended, reconnecting")
            return "RETRY"
        if not self.current:
            return None
        dur = self.status.get("dur") or self.current["duration"] or 0
        self._log("finished #%s at %.0fs of %.0fs", self.current["id"], self.last_pos, dur)
        if dur > 120 and self.last_pos < dur - 60:
            # stream ended early (dropped connection) — not a real end of episode
            if self.log:
                self.log.warning("premature end of stream at %.0f/%.0f, resuming", self.last_pos, dur)
            return "RETRY"
        if self.db.get("autoplay") == "1":
            return self.next(mark_played=True)
        self._finish(self.current["id"])
        return None

    # ---------- helpers ----------
    def save_position(self):
        if not self.current or not self.status or self.status.get("idle"):
            return
        pos, dur = self.status.get("pos") or 0, self.status.get("dur") or 0
        if dur and pos / dur >= self.DONE_FRACTION:
            self.db.set_played(self.current["id"], True)
        else:
            self.db.save_position(self.current["id"], pos, dur)

    def _finish(self, eid):
        self.db.set_played(eid, True)

    def previous(self):
        """The Back button: go to the episode you were on before this one, at the spot you left it, and put
        the current episode at the front of Up Next so Next brings you straight back. With no earlier
        episode, restart the current one. Returns the episode now playing (or None)."""
        cur = self.current["id"] if self.current else None
        hist = self._history()
        pick = None
        while hist:
            eid, pos = hist.pop()
            if eid != cur and self.db.episode(eid):
                pick = (eid, pos)
                break
        self._save_history(hist)
        if pick is None:
            if self.current:
                self.player.seek_abs(0)
                if self.status.get("paused"):
                    self.player.toggle_pause()
            return self.current
        self._log("back on #%s -> #%s at %.0fs", cur, pick[0], pick[1])
        if cur is not None:
            self.save_position()
            self.db.add_to_playlist(UP_NEXT_ID, [cur], front=True)
        self.db.set_played(pick[0], False)
        if pick[1] > 0:
            self.db.save_position(pick[0], pick[1], None)
        self.status = {}
        return self.play(pick[0], None, record=False)

    # History of episodes left behind (newest last): "id@seconds,...", the last 30.
    def _history(self):
        out = []
        for item in (self.db.get("history") or "").split(","):
            eid, _, pos = item.partition("@")
            if eid.isdigit():
                try:
                    out.append((int(eid), float(pos or 0)))
                except ValueError:
                    out.append((int(eid), 0.0))
        return out

    def _save_history(self, hist):
        self.db.set("history", ",".join(f"{e}@{p:.0f}" for e, p in hist[-30:]))

    def _push_history(self, eid, pos):
        hist = [h for h in self._history() if h[0] != eid]
        hist.append((eid, pos))
        self._save_history(hist)

    def _pos_now(self):
        if self.status.get("idle", True):
            return self.last_pos if self.current and self.last_pos > 5 else 0
        pos, dur = self.status.get("pos") or 0, self.status.get("dur") or 0
        return 0 if dur and pos >= dur * self.DONE_FRACTION else pos

    def next_station(self, step=1):
        """Radio "next"/"back": the favorite after (or before) the one playing, alphabetical, wrapping.
        Returns the station dict, or None if there's no other favorite to go to."""
        favs = self.db.radio_favs()
        if not favs:
            return None
        cur = (self.radio or {}).get("uuid")
        i = next((n for n, f in enumerate(favs) if f["uuid"] == cur), None)
        st = favs[(0 if step > 0 else -1) if i is None else (i + step) % len(favs)]
        return None if st["uuid"] == cur else st

    def _show_next(self, cur):
        ep = self.db.episode(cur)
        if not ep:
            return None
        ids = [(r["id"], r["played"]) for r in self.db.episodes_for(ep["podcast_id"])]
        after = next((i for i, (e, _) in enumerate(ids) if e == cur), -1)
        return next((e for e, played in ids[after + 1:] if not played), None)

    def _next_id(self, cur):
        ctx = self.context if self.context is not None else UP_NEXT_ID
        nxt = self.db.next_in_playlist(ctx, cur)
        if ctx == UP_NEXT_ID and self.db.get("remove_played_from_up_next") == "1":
            self.db.remove_from_playlist(UP_NEXT_ID, [cur])
            if nxt is None:
                nxt = self.db.next_in_playlist(UP_NEXT_ID, None)
        if nxt is None and ctx != UP_NEXT_ID:
            # playlist ran out -> continue with Up Next
            self.context = None
            nxt = self.db.next_in_playlist(UP_NEXT_ID, None)
            if nxt == cur:
                nxt = self.db.next_in_playlist(UP_NEXT_ID, cur)
        return nxt
