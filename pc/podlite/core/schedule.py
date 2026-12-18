"""Night Owl schedule: switch Night Owl mode on and off at set times.

The schedule only acts when its window starts or ends, so switching Night Owl by hand in between
sticks until the next start or end time. Same rules and setting names as the Android app.
"""
import time


def parse_hhmm(text):
    """'22:00' / '7:30' / '0700' -> minutes after midnight, or None."""
    t = (text or "").strip().replace(".", ":")
    if ":" not in t and t.isdigit() and len(t) in (3, 4):
        t = t[:-2] + ":" + t[-2:]
    try:
        h, m = (int(x) for x in t.split(":"))
    except ValueError:
        return None
    if 0 <= h <= 23 and 0 <= m <= 59:
        return h * 60 + m
    return None


def in_window(now_min, start, end):
    if start == end:
        return False
    if start < end:
        return start <= now_min < end
    return now_min >= start or now_min < end      # crosses midnight, e.g. 22:00-07:00


def apply(db, now=None):
    """Call every minute or so. Returns True if it changed the night_owl setting."""
    if db.get("night_owl_auto") != "1":
        return False
    start, end = parse_hhmm(db.get("night_owl_from")), parse_hhmm(db.get("night_owl_to"))
    if start is None or end is None:
        return False
    lt = time.localtime(now)
    want = "1" if in_window(lt.tm_hour * 60 + lt.tm_min, start, end) else "0"
    if db.get("night_owl_sched_state") == want:
        return False                                # no boundary crossed since last check
    db.set("night_owl_sched_state", want)
    if (db.get("night_owl") or "0") == want:
        return False
    db.set("night_owl", want)
    return True
