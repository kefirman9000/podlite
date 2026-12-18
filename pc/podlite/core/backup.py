"""Backup file shared by the PC and Android apps (plain JSON).

Episodes are identified by (feed URL, episode guid), so a backup from one device lines up with the
other device's library. Import merges: nothing you already have is deleted.
"""
import json
import time

FORMAT = "podlite-backup"
# Keep this list in step with Backup.kt on Android.
SETTINGS = ["accent", "speed", "skip_back", "skip_forward", "autoplay", "country", "video", "viz", "night_owl",
            "remove_played_from_up_next", "night_owl_auto", "night_owl_from", "night_owl_to",
            "download_ahead", "download_wifi_only"]


def export_backup(db, path):
    c = db.c
    pods = [dict(r) for r in c.execute("SELECT id, feed_url, title, author, itunes_id, genres FROM podcasts")]
    feed_of = {p["id"]: p["feed_url"] for p in pods}
    in_lists = {r[0] for r in c.execute("SELECT episode_id FROM playlist_items")}
    eps = []
    for r in c.execute("SELECT id, podcast_id, guid, title, pub_ts, duration, audio_url, position, played FROM episodes"):
        if r["played"] or r["position"] > 5 or r["id"] in in_lists:
            eps.append({"feed": feed_of.get(r["podcast_id"], ""), "guid": r["guid"], "title": r["title"],
                        "pub": r["pub_ts"], "duration": r["duration"], "url": r["audio_url"],
                        "position": round(r["position"], 1), "played": bool(r["played"])})
    ep_key = {r[0]: (feed_of.get(r[1], ""), r[2]) for r in c.execute("SELECT id, podcast_id, guid FROM episodes")}
    playlists = []
    for pl in c.execute("SELECT id, name, builtin FROM playlists"):
        items = [{"feed": ep_key[e][0], "guid": ep_key[e][1]} for (e,) in
                 c.execute("SELECT episode_id FROM playlist_items WHERE playlist_id=? ORDER BY pos", (pl["id"],))
                 if e in ep_key]
        playlists.append({"name": pl["name"], "up_next": bool(pl["builtin"]), "items": items})
    radio = [{k: r[k] for k in ("uuid", "name", "url", "tags", "country", "codec", "bitrate")}
             for r in db.radio_favs()]
    data = {"format": FORMAT, "version": 1, "exported": time.strftime("%Y-%m-%dT%H:%M:%S"), "from": "pc",
            "podcasts": [{k: p[k] for k in ("feed_url", "title", "author", "itunes_id", "genres")} for p in pods],
            "episodes": eps, "playlists": playlists, "radio": radio,
            "settings": {k: db.get(k) for k in SETTINGS}}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    return {"podcasts": len(pods), "episodes": len(eps), "playlists": len(playlists), "radio": len(radio)}


def import_backup(db, path, apply_settings=True):
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if data.get("format") != FORMAT:
        raise ValueError("Not a PodLite backup file")
    c = db.c
    new_pods = []
    for p in data.get("podcasts", []):
        if not p.get("feed_url"):
            continue
        if not db.podcast_by_feed(p["feed_url"]):
            new_pods.append(db.add_podcast(p["feed_url"], p.get("title", ""), p.get("author", ""),
                                           p.get("itunes_id", ""), p.get("genres", "")))
    pid_of = {r[1]: r[0] for r in c.execute("SELECT id, feed_url FROM podcasts")}

    def ep_id(feed, guid, e=None):
        pid = pid_of.get(feed)
        if pid is None:
            return None
        r = c.execute("SELECT id FROM episodes WHERE podcast_id=? AND guid=?", (pid, guid)).fetchone()
        if r:
            return r[0]
        if e is None:
            return None
        cur = c.execute("""INSERT INTO episodes(podcast_id,guid,title,pub_ts,duration,audio_url)
                           VALUES(?,?,?,?,?,?)""", (pid, guid, e.get("title", ""), e.get("pub", 0),
                                                    int(e.get("duration") or 0), e.get("url", "")))
        return cur.lastrowid

    n_eps = 0
    for e in data.get("episodes", []):
        eid = ep_id(e.get("feed"), e.get("guid"), e)
        if eid is None:
            continue
        if e.get("played"):
            c.execute("UPDATE episodes SET played=1, position=0 WHERE id=?", (eid,))
        elif e.get("position", 0) > 5:
            c.execute("UPDATE episodes SET position=MAX(position, ?) WHERE id=? AND played=0", (e["position"], eid))
        n_eps += 1
    c.commit()

    n_pl = 0
    for pl in data.get("playlists", []):
        if pl.get("up_next"):
            plid = 1
        else:
            r = c.execute("SELECT id FROM playlists WHERE name=? AND builtin=0", (pl["name"],)).fetchone()
            plid = r[0] if r else db.create_playlist(pl["name"])
        have = {r[0] for r in c.execute("SELECT episode_id FROM playlist_items WHERE playlist_id=?", (plid,))}
        ids = [i for i in (ep_id(it.get("feed"), it.get("guid")) for it in pl.get("items", [])) if i and i not in have]
        if ids:
            db.add_to_playlist(plid, ids)
        n_pl += 1

    for st in data.get("radio", []):
        if st.get("uuid") and st.get("url"):
            db.add_radio_fav(dict(st, homepage=st.get("homepage", "")))

    if apply_settings:
        for k, v in (data.get("settings") or {}).items():
            if k in SETTINGS and v not in (None, ""):
                db.set(k, v)
    return {"new_podcasts": new_pods, "episodes": n_eps, "playlists": n_pl, "radio": len(data.get("radio", []))}
