"""Podcast search and suggestions via Apple's free public podcast directory (no API key)."""
import urllib.parse
from collections import Counter

from . import net

SEARCH = "https://itunes.apple.com/search?"
LOOKUP = "https://itunes.apple.com/lookup?"
TOP = "https://itunes.apple.com/{cc}/rss/toppodcasts/limit={n}{genre}/json"
ROOT_GENRE = "26"  # "Podcasts" — present on every show, useless for matching


def _result(r):
    ids = [g for g in (r.get("genreIds") or []) if g != ROOT_GENRE]
    names = [g for g in (r.get("genres") or []) if g != "Podcasts"]
    genres = "|".join(f"{i}:{n}" for i, n in zip(ids, names))
    return {
        "itunes_id": str(r.get("collectionId") or r.get("trackId") or ""),
        "title": r.get("collectionName") or r.get("trackName") or "",
        "author": r.get("artistName") or "",
        "feed_url": r.get("feedUrl") or "",
        "genre": r.get("primaryGenreName") or "",
        "genres": genres,
        "episodes": r.get("trackCount") or 0,
        "latest": r.get("releaseDate") or "",
    }


def search(term, country="us", limit=50):
    q = urllib.parse.urlencode({"term": term, "media": "podcast", "entity": "podcast",
                                "limit": limit, "country": country})
    data = net.get_json(SEARCH + q)
    return [x for x in (_result(r) for r in data.get("results", [])) if x["feed_url"]]


def lookup(ids, country="us"):
    out = []
    ids = [str(i) for i in ids if i]
    for i in range(0, len(ids), 150):
        q = urllib.parse.urlencode({"id": ",".join(ids[i:i + 150]), "entity": "podcast", "country": country})
        data = net.get_json(LOOKUP + q)
        out += [x for x in (_result(r) for r in data.get("results", [])) if x["feed_url"]]
    return out


def top_ids(country="us", genre_id=None, n=50):
    url = TOP.format(cc=country, n=n, genre=f"/genre={genre_id}" if genre_id else "")
    data = net.get_json(url)
    entries = data.get("feed", {}).get("entry", [])
    if isinstance(entries, dict):
        entries = [entries]
    return [e["id"]["attributes"]["im:id"] for e in entries if "id" in e]


def top(country="us", genre_id=None, n=50):
    ids = top_ids(country, genre_id, n)
    order = {i: k for k, i in enumerate(ids)}
    res = lookup(ids, country)
    res.sort(key=lambda r: order.get(r["itunes_id"], 1e9))
    return res


def _genre_pairs(genres_field):
    for part in (genres_field or "").split("|"):
        if ":" in part:
            gid, name = part.split(":", 1)
            if gid != ROOT_GENRE and name:
                yield gid, name


def suggestions(followed, country="us", per_genre=25, max_genres=4, exclude_feeds=(), exclude_ids=()):
    """followed: iterable of dicts/rows with a 'genres' field ("id:name|...").

    Ranks top shows in the genres you follow most; shows appearing in several of
    your genres rank higher. Falls back to search by genre name, then to the overall chart.
    Returns list of result dicts with an added 'why' field.
    """
    counts = Counter()
    names = {}
    for p in followed:
        for gid, name in _genre_pairs(p["genres"]):
            key = gid or name
            counts[key] += 1
            names[key] = name
    exclude_feeds, exclude_ids = set(exclude_feeds), set(exclude_ids)
    scored = {}

    def add(results, why, weight):
        for rank, r in enumerate(results):
            if r["feed_url"] in exclude_feeds or r["itunes_id"] in exclude_ids:
                continue
            k = r["feed_url"]
            s = weight * (1.0 - rank / (len(results) + 1))
            if k in scored:
                scored[k]["score"] += s
                if why not in scored[k]["why"]:
                    scored[k]["why"] += ", " + why
            else:
                scored[k] = dict(r, score=s, why=why)

    errors = []
    for key, c in counts.most_common(max_genres):
        name = names[key]
        try:
            if key.isdigit():
                res = top(country, key, per_genre)
            else:
                res = search(name, country, per_genre)
        except Exception as e:  # chart endpoint missing -> search by name
            errors.append(e)
            try:
                res = search(name, country, per_genre)
            except Exception as e2:
                errors.append(e2)
                continue
        add(res, f"Top in {name}", float(c))

    if not scored:
        try:
            add(top(country, None, 50), "Top podcasts", 1.0)
        except Exception as e:
            errors.append(e)
            if not counts:
                raise
    if not scored and errors:
        raise errors[-1]
    return sorted(scored.values(), key=lambda r: -r["score"])
