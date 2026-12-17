"""OPML import/export for moving subscriptions between apps."""
import xml.etree.ElementTree as ET
from xml.sax.saxutils import quoteattr


def read_opml(path):
    tree = ET.parse(path)
    out = []
    for o in tree.iter("outline"):
        url = o.get("xmlUrl") or o.get("xmlurl") or o.get("url")
        if url and url.startswith("http"):
            out.append({"feed_url": url.strip(), "title": o.get("title") or o.get("text") or ""})
    return out


def write_opml(path, podcasts):
    lines = ['<?xml version="1.0" encoding="UTF-8"?>', '<opml version="2.0">',
             "<head><title>PodLite subscriptions</title></head>", "<body>"]
    for p in podcasts:
        t = quoteattr(p["title"] or p["feed_url"])
        lines.append(f'  <outline type="rss" text={t} title={t} xmlUrl={quoteattr(p["feed_url"])}/>')
    lines += ["</body>", "</opml>"]
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
