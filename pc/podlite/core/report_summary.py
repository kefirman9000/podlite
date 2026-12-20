"""Turns the session logs into a short plain-text summary that can be pasted into a chat.

The same rules live in android/.../ReportSummary.kt; keep the two in step.
It finds every time playback stopped while something was playing and didn't come
back by itself within a few minutes, plus times the log went silent mid-play
(the app was frozen or killed), and shows the lines leading up to each one.
"""
import re
from datetime import datetime, timedelta

LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)(?:[.,]\d+)?\s+([A-Z]+)\s+(.*)$")
RESUME_WINDOW = timedelta(minutes=3)   # a stop that recovers within this is not reported
SILENCE = timedelta(minutes=3)         # heartbeats come every minute while playing
RETRY = re.compile(r"^retry \d+ in (\d+)s")
MAX_INCIDENTS = 8
CONTEXT_BEFORE = 10
CONTEXT_AFTER = 4
MAX_LINE = 220

# A line that means playback stopped, or may have.
STOP_WORDS = ("isPlaying=false", "playWhenReady=false", "state IDLE", "state ENDED", "queue finished",
              "giving up", "player died", "player error", "service destroyed", "task removed",
              "CRASH", "Uncaught exception", "playback suppressed", "mpv connection lost")
# A line that is noise in a timeline.
QUIET_WORDS = ("daily charts", "feed ", "chart ", "saved #", "follow ", "tracks:")

HINTS = [
    ("audio focus lost", "another app or a call took the audio"),
    ("headphones unplugged", "headphones or Bluetooth disconnected"),
    ("BECOMING_NOISY", "headphones or Bluetooth disconnected"),
    ("(user)", "a pause from a button: the app, notification, headset or a Bluetooth device"),
    ("queue finished", "nothing left to play"),
    ("giving up", "the stream kept failing and retries ran out"),
    ("player died", "the mpv audio engine stopped"),
    ("mpv connection lost", "the mpv audio engine stopped"),
    ("task removed", "the app was swiped away"),
    ("service destroyed", "the playback service was shut down"),
    ("CRASH", "the app crashed"),
    ("Uncaught exception", "the app crashed"),
    ("playback suppressed", "the system muted playback"),
    ("network lost", "the network dropped"),
    ("Doze on", "the phone went into deep sleep (Doze)"),
    ("low memory", "the phone was low on memory"),
    ("fg=false", "the playback service wasn't running in the foreground"),
    ("nothing to skip to", "retries ran out with nothing queued"),
]


def parse(text):
    """Log text -> list of [datetime, level letter, message]. Continuation lines (stack traces)
    add their first line to the entry above."""
    out = []
    extra = 0
    for raw in text.splitlines():
        m = LINE.match(raw)
        if m:
            try:
                ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
            except ValueError:
                continue
            out.append([ts, m.group(2)[0], m.group(3)])
            extra = 0
        elif out and raw.strip() and extra < 1:
            out[-1][2] += " | " + raw.strip()
            extra += 1
    return out


def is_beat(msg):
    return msg.startswith("heartbeat")


def beat_playing(msg):
    return "playing=true" in msg or "paused=False" in msg


def says_playing(msg):
    return (is_beat(msg) and beat_playing(msg)) or msg.startswith("isPlaying=true")


def is_stop(msg):
    if is_beat(msg):
        return not beat_playing(msg)
    return msg == "exit" or any(w in msg for w in STOP_WORDS)


def fmt(e):
    return f"{e[0]:%m-%d %H:%M:%S} {e[1]} {e[2][:MAX_LINE]}"


def hint_for(lines):
    found = []
    for e in lines:
        for word, h in HINTS:
            if word == "(user)" and not is_stop(e[2]):
                continue  # "(user)" on a play line is not a reason for a stop
            if word in e[2] and h not in found:
                found.append(h)
    return found


def compact(entries):
    """Timeline lines with runs of heartbeats folded into one line."""
    out, run = [], []

    def flush():
        if not run:
            return
        if len(run) == 1:
            out.append(fmt(run[0]))
        else:
            state = "playing" if beat_playing(run[-1][2]) else "not playing"
            out.append(f"{run[0][0]:%m-%d %H:%M:%S} . {len(run)} heartbeats until {run[-1][0]:%H:%M:%S} "
                       f"({state}); last: {run[-1][2][:120]}")
        run.clear()

    for e in entries:
        if is_beat(e[2]):
            run.append(e)
        else:
            flush()
            if not any(w in e[2] for w in QUIET_WORDS) or e[1] in "WE":
                out.append(fmt(e))
    flush()
    return out


def find_incidents(sessions):
    """sessions: list of (name, entries). Returns list of dicts, oldest first."""
    found = []
    for si, (name, ents) in enumerate(sessions):
        playing = False
        live = si == len(sessions) - 1   # the running session: its log just hasn't gone on yet
        for i, e in enumerate(ents):
            ts, _, msg = e
            nxt = ents[i + 1] if i + 1 < len(ents) else None
            if says_playing(msg):
                playing = True
            elif playing and is_stop(msg):
                # Did it start again on its own soon after?
                back = any(says_playing(x[2]) for x in ents[i + 1:]
                           if x[0] - ts <= RESUME_WINDOW)
                if not back:
                    found.append(dict(kind="stopped", at=ts, session=name, ents=ents, idx=i,
                                      what=f"Playback stopped: {msg[:160]}"))
                    playing = False
            m = RETRY.match(msg)
            later = next((x for x in ents[i + 1:] if (x[0] - ts).total_seconds() > 1), None) if m else None
            if later and (later[0] - ts).total_seconds() > int(m.group(1)) + 120:
                mins = int((later[0] - ts).total_seconds() // 60)
                found.append(dict(kind="stalled", at=ts, session=name, ents=ents, idx=i,
                                  what=f"A retry was due in {m.group(1)}s but nothing happened for {mins} min "
                                       f"({ts:%H:%M}–{later[0]:%H:%M}): the phone slept through the retry"))
            if playing and nxt is not None and nxt[0] - ts > SILENCE:
                mins = int((nxt[0] - ts).total_seconds() // 60)
                found.append(dict(kind="silent", at=ts, session=name, ents=ents, idx=i,
                                  what=f"Log went silent for {mins} min while playing "
                                       f"({ts:%H:%M}–{nxt[0]:%H:%M}): the app was frozen or asleep"))
            if playing and nxt is None and not live:
                after = sessions[si + 1][1][0][0] if si + 1 < len(sessions) and sessions[si + 1][1] else None
                when = f"; the app next started {after:%m-%d %H:%M}" if after else ""
                found.append(dict(kind="killed", at=ts, session=name, ents=ents, idx=i,
                                  what=f"Log ends while playing (last line {ts:%m-%d %H:%M:%S}){when}: "
                                       f"the app was killed or crashed without a trace"))
    found.sort(key=lambda x: x["at"])
    return found


def summarize(sessions, header_lines, note=""):
    """sessions: list of (file name, log text), oldest first. Returns the summary text."""
    parsed = [(n, parse(t)) for n, t in sessions]
    parsed = [(n, e) for n, e in parsed if e]
    out = ["PodLite bug report — paste this to Claude", ""]
    out += header_lines
    out += ["", "What happened (user): " + (note.strip() or "(not given)"), ""]

    incidents = find_incidents(parsed)
    all_ents = [e for _, ents in parsed for e in ents]

    # ---- findings
    findings = []
    state = next((e[2] for e in reversed(all_ents) if "batteryOptimizationIgnored=" in e[2]), "")
    if "batteryOptimizationIgnored=false" in state:
        findings.append("Battery optimization is ON for PodLite: Android may freeze it at night.")
    if "bgRestricted=true" in state:
        findings.append("Background use is RESTRICTED for PodLite in Android settings.")
    if "powerSave=true" in state:
        findings.append("Battery saver was on at some point.")
    exits = [e[2] for e in all_ents if e[2].startswith("previous exit:")]
    if exits:
        seen, uniq = set(), []
        for x in exits:
            if x not in seen:
                seen.add(x)
                uniq.append(x)
        findings.append("Android's record of how recent runs ended:\n    " +
                        "\n    ".join(x[:MAX_LINE] for x in uniq[-5:]))
    counts = {
        "player errors": sum(any(w in e[2] for w in ("player error", "play error", "player died")) for e in all_ents),
        "retries": sum(e[2].startswith("retry") or "radio retry" in e[2] for e in all_ents),
        "audio focus losses": sum("audio focus lost" in e[2] for e in all_ents),
        "headphone disconnects": sum("headphones unplugged" in e[2] for e in all_ents),
        "crashes": sum("CRASH" in e[2] or "Uncaught" in e[2] for e in all_ents),
    }
    c = ", ".join(f"{v} {k}" for k, v in counts.items() if v)
    if c:
        findings.append("Across these logs: " + c + ".")
    if not incidents:
        findings.append("No unexpected stop found in these logs. If it stopped, it may have been "
                        "longer ago than the last few sessions.")
    else:
        night = [x for x in incidents if x["at"].hour >= 22 or x["at"].hour < 8]
        findings.append(f"{len(incidents)} unexpected stop(s) found"
                        + (f", {len(night)} between 22:00 and 08:00." if night else "."))
    out.append("== Findings")
    out += ["- " + f for f in findings]

    # ---- incidents, newest first
    for n, x in enumerate(reversed(incidents[-MAX_INCIDENTS:]), 1):
        ents, i = x["ents"], x["idx"]
        before = [e for e in ents[:i] if not is_beat(e[2])][-CONTEXT_BEFORE:]
        last_beat = next((e for e in reversed(ents[:i + 1]) if is_beat(e[2])), None)
        picked = before + [e for e in (last_beat, ents[i]) if e is not None]
        ctx, seen = [], set()
        for e in sorted(picked, key=lambda e: e[0]):
            if id(e) not in seen:
                seen.add(id(e))
                ctx.append(e)
        after = ents[i + 1:i + 1 + CONTEXT_AFTER]
        out += ["", f"== Stop {n}: {x['at']:%a %m-%d %H:%M:%S} ({x['session']})", x["what"]]
        hints = hint_for(ctx[-6:])
        if hints:
            out.append("Likely: " + "; ".join(hints))
        out.append("Before:")
        out += ["  " + fmt(e) for e in ctx]
        if after:
            out.append("After:")
            out += ["  " + fmt(e) for e in after]

    # ---- recent timeline
    if parsed:
        name, ents = parsed[-1]
        tl = compact(ents)[-40:]
        out += ["", f"== Latest session {name} (last {len(tl)} events)"]
        out += ["  " + t for t in tl]
        if len(parsed) > 1:
            out += ["", "== Earlier sessions"]
            for name, ents in parsed[:-1]:
                beats = sum(is_beat(e[2]) for e in ents)
                out.append(f"  {name}: {ents[0][0]:%m-%d %H:%M} to {ents[-1][0]:%m-%d %H:%M}, "
                           f"{len(ents)} lines, {beats} heartbeats; last: {ents[-1][2][:100]}")
    return "\n".join(out)
