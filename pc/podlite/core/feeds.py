"""RSS podcast feed parsing with the stdlib only."""
import hashlib
import html
import re
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from datetime import datetime

from . import net

NS = {
    "itunes": "http://www.itunes.com/dtds/podcast-1.0.dtd",
    "content": "http://purl.org/rss/1.0/modules/content/",
    "atom": "http://www.w3.org/2005/Atom",
    "media": "http://search.yahoo.com/mrss/",
}
_ATOM = "{http://www.w3.org/2005/Atom}"

_TAG_RE = re.compile(r"<[^>]+>")
_BR_RE = re.compile(r"<\s*(br|/p|/div|/li|/h\d)\s*/?\s*>", re.I)
_WS_RE = re.compile(r"[ \t\r\f\v]+")
_NL_RE = re.compile(r"\n\s*\n+")
_BAD_AMP = re.compile(r"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)")
VIDEO_EXT = re.compile(r"\.(mp4|m4v|mov|webm|mkv)(\?|$)", re.I)
_AUDIO_EXT = re.compile(r"\.(mp3|m4a|aac|ogg|opus|wav|flac|mp4|m4b)(\?|$)", re.I)


def html_to_text(s, limit=20000):
    if not s:
        return ""
    s = _BR_RE.sub("\n", s)
    s = _TAG_RE.sub("", s)
    s = html.unescape(s)
    s = _WS_RE.sub(" ", s)
    s = _NL_RE.sub("\n\n", s).strip()
    return s[:limit]


def parse_duration(s):
    if not s:
        return 0
    s = s.strip()
    try:
        if ":" in s:
            parts = [float(p) for p in s.split(":")]
            secs = 0.0
            for p in parts:
                secs = secs * 60 + p
            return int(secs)
        return int(float(s))
    except ValueError:
        return 0


def parse_date(s):
    if not s:
        return 0.0
    s = s.strip()
    try:
        return parsedate_to_datetime(s).timestamp()
    except Exception:
        pass
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d"):
        try:
            d = datetime.strptime(s.replace("Z", "+0000") if "%z" in fmt else s, fmt)
            return d.timestamp()
        except Exception:
            continue
    return 0.0


def _text(el, path):
    f = el.find(path, NS)
    return (f.text or "").strip() if f is not None and f.text else ""


def _xml_root(data):
    try:
        return ET.fromstring(data)
    except ET.ParseError:
        txt = data.decode("utf-8", "replace")
        txt = _BAD_AMP.sub("&amp;", txt)
        # drop a broken leading BOM/whitespace and the declaration's encoding (we decoded already)
        txt = re.sub(r"^\s*<\?xml[^>]*\?>", "", txt.lstrip("\ufeff"))
        return ET.fromstring(txt)


def parse_feed(data):
    """data: bytes of an RSS document. Returns a dict with channel info and episodes."""
    root = _xml_root(data)
    if root.tag == _ATOM + "feed":
        return _parse_atom(root)
    ch = root.find("channel")
    if ch is None:
        raise ValueError("not an RSS podcast feed")

    cats = []
    for c in ch.findall("itunes:category", NS):
        t = c.get("text")
        if t:
            cats.append(":" + t)
    feed = {
        "title": html.unescape(_text(ch, "title")),
        "author": _text(ch, "itunes:author") or _text(ch, "managingEditor"),
        "description": html_to_text(_text(ch, "description") or _text(ch, "itunes:summary"), 4000),
        "link": _text(ch, "link"),
        "genres": "|".join(cats),
        "episodes": [],
    }
    for it in ch.findall("item"):
        url = ""
        mtype = ""
        enc = it.find("enclosure")
        if enc is not None:
            url = enc.get("url", "")
            mtype = enc.get("type", "")
        if not url:
            m = it.find("media:content", NS)
            if m is not None:
                url = m.get("url", "")
        if not url:
            link = _text(it, "link")
            if _AUDIO_EXT.search(link):
                url = link
        if not url:
            continue
        title = html.unescape(_text(it, "title")) or "(untitled)"
        guid = _text(it, "guid") or url or hashlib.sha1(title.encode()).hexdigest()
        desc = (_text(it, "content:encoded") or _text(it, "description") or _text(it, "itunes:summary"))
        feed["episodes"].append({
            "guid": guid,
            "title": title,
            "pub_ts": parse_date(_text(it, "pubDate")),
            "duration": parse_duration(_text(it, "itunes:duration")),
            "audio_url": url.strip(),
            "description": html_to_text(desc),
            "link": _text(it, "link"),
            "media": "video" if mtype.startswith("video") or VIDEO_EXT.search(url) else "",
        })
    feed["episodes"].sort(key=lambda e: e["pub_ts"], reverse=True)
    return feed


def _parse_atom(root):
    a = _ATOM
    feed = {
        "title": (root.findtext(a + "title") or "").strip(),
        "author": (root.findtext(f"{a}author/{a}name") or "").strip(),
        "description": html_to_text(root.findtext(a + "subtitle") or ""),
        "link": "",
        "genres": "",
        "episodes": [],
    }
    for en in root.findall(a + "entry"):
        url = ""
        for l in en.findall(a + "link"):
            if l.get("rel") == "enclosure":
                url = l.get("href", "")
        if not url:
            continue
        title = (en.findtext(a + "title") or "(untitled)").strip()
        feed["episodes"].append({
            "guid": (en.findtext(a + "id") or url).strip(),
            "title": title,
            "pub_ts": parse_date(en.findtext(a + "published") or en.findtext(a + "updated") or ""),
            "duration": 0,
            "audio_url": url,
            "description": html_to_text(en.findtext(a + "summary") or en.findtext(a + "content") or ""),
            "link": "",
        })
    feed["episodes"].sort(key=lambda e: e["pub_ts"], reverse=True)
    return feed


def download_feed(url, etag="", last_modified=""):
    """Returns (feed_dict, etag, last_modified), or None if not modified."""
    try:
        data, et, lm = net.fetch(url, etag, last_modified)
    except net.NotModified:
        return None
    return parse_feed(data), et, lm
