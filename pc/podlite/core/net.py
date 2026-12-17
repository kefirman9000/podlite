"""Tiny HTTP helper (stdlib only): gzip, conditional GET, timeouts."""
import gzip
import json
import urllib.error
import urllib.request
import zlib

UA = "PodLite/0.1 (+lightweight podcast player)"
TIMEOUT = 20


class NotModified(Exception):
    pass


def fetch(url, etag="", last_modified="", timeout=TIMEOUT, max_bytes=30_000_000):
    """Returns (body_bytes, etag, last_modified). Raises NotModified on 304."""
    headers = {"User-Agent": UA, "Accept-Encoding": "gzip, deflate", "Accept": "*/*"}
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = r.read(max_bytes + 1)
            enc = (r.headers.get("Content-Encoding") or "").lower()
            new_etag = r.headers.get("ETag") or ""
            new_lm = r.headers.get("Last-Modified") or ""
    except urllib.error.HTTPError as e:
        if e.code == 304:
            raise NotModified()
        raise
    if len(data) > max_bytes:
        raise ValueError("response too large")
    if enc == "gzip":
        data = gzip.decompress(data)
    elif enc == "deflate":
        try:
            data = zlib.decompress(data)
        except zlib.error:
            data = zlib.decompress(data, -zlib.MAX_WBITS)
    return data, new_etag, new_lm


def get_json(url, timeout=TIMEOUT):
    data, _, _ = fetch(url, timeout=timeout)
    return json.loads(data.decode("utf-8", "replace"))
