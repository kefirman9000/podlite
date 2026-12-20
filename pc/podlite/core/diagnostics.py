"""Session logs and bug-report zips, plus keeping the PC awake during playback."""
import glob
import logging
import os
import platform
import subprocess
import sys
import time
import zipfile

from . import report_summary

VERSION = "0.2.0"
KEEP_LOGS = 15


def setup_logging(data_dir):
    """One log file per app session in <data>/logs; old ones pruned. Returns (logger, path)."""
    d = os.path.join(data_dir, "logs")
    os.makedirs(d, exist_ok=True)
    for old in sorted(glob.glob(os.path.join(d, "session-*.log")))[:-KEEP_LOGS]:
        try:
            os.remove(old)
        except OSError:
            pass
    path = os.path.join(d, time.strftime("session-%Y%m%d-%H%M%S.log"))
    log = logging.getLogger("podlite")
    log.setLevel(logging.DEBUG)
    log.handlers.clear()
    h = logging.FileHandler(path, encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)-5s %(message)s", "%Y-%m-%d %H:%M:%S"))
    log.addHandler(h)
    log.info("PodLite %s starting | Python %s | %s", VERSION, sys.version.split()[0], platform.platform())

    def hook(t, v, tb):
        log.critical("Uncaught exception", exc_info=(t, v, tb))
        sys.__excepthook__(t, v, tb)
    sys.excepthook = hook
    return log, path


def _system_lines(db, mpv_exe):
    lines = [
        f"PodLite {VERSION}",
        f"Created: {time.strftime('%Y-%m-%d %H:%M:%S %z')}",
        f"OS: {platform.platform()}",
        f"Python: {sys.version}",
        f"Frozen exe: {getattr(sys, 'frozen', False)}",
        f"mpv: {mpv_exe or '(not found)'}",
    ]
    if mpv_exe:
        try:
            v = subprocess.run([mpv_exe, "--version"], capture_output=True, text=True, timeout=5,
                               creationflags=0x08000000 if os.name == "nt" else 0).stdout.splitlines()
            lines.append("mpv version: " + (v[0] if v else "?"))
        except Exception as e:
            lines.append(f"mpv version: error {e}")
    if os.name == "nt":
        try:
            out = subprocess.run(["powercfg", "/requests"], capture_output=True, text=True, timeout=5,
                                 creationflags=0x08000000).stdout
            lines += ["", "powercfg /requests:", out]
        except Exception:
            pass
    lines += ["", "Settings:"]
    for r in db.c.execute("SELECT key, value FROM settings ORDER BY key"):
        lines.append(f"  {r[0]} = {r[1]}")
    n_pod = db.c.execute("SELECT COUNT(*) FROM podcasts").fetchone()[0]
    n_ep = db.c.execute("SELECT COUNT(*) FROM episodes").fetchone()[0]
    lines += [f"Podcasts followed: {n_pod}", f"Episodes stored: {n_ep}"]
    return lines


def _tail(path, limit=1_500_000):
    with open(path, "rb") as f:
        size = os.path.getsize(path)
        if size > limit:
            f.seek(size - limit)
        return f.read().decode("utf-8", "replace")


def bug_summary(data_dir, db, mpv_exe="", note=""):
    """Plain-text summary of the recent session logs, for pasting into a chat."""
    logs = sorted(glob.glob(os.path.join(data_dir, "logs", "session-*.log")))[-10:]
    sessions = [(os.path.basename(p), _tail(p)) for p in logs]
    head = [f"PodLite {VERSION}", f"Created: {time.strftime('%Y-%m-%d %H:%M:%S %z')}",
            f"OS: {platform.platform()}", f"mpv: {mpv_exe or '(not found)'}"]
    text = report_summary.summarize(sessions, head, note)
    upd = os.path.join(data_dir, "logs", "update.log")
    if os.path.isfile(upd):
        tail = _tail(upd, 20_000).splitlines()[-15:]
        text += "\n\n== Update log (last lines)\n" + "\n".join("  " + x for x in tail)
    return text


def make_bug_report(data_dir, db, out_path, mpv_exe="", note="", summary=None):
    """Zip recent session logs + environment + settings + the summary."""
    lines = _system_lines(db, mpv_exe)
    if note:
        lines += ["", "User note:", note]
    logs = sorted(glob.glob(os.path.join(data_dir, "logs", "session-*.log")))[-4:]
    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("summary.txt", summary if summary is not None else bug_summary(data_dir, db, mpv_exe, note))
        z.writestr("system-info.txt", "\n".join(lines))
        for p in logs:
            z.write(p, "logs/" + os.path.basename(p))
        upd = os.path.join(data_dir, "logs", "update.log")
        if os.path.isfile(upd):
            z.write(upd, "logs/update.log")
    return out_path


class KeepAwake:
    """Stops Windows from sleeping while audio plays (the display may still turn off)."""
    ES_CONTINUOUS = 0x80000000
    ES_SYSTEM_REQUIRED = 0x00000001
    ES_AWAYMODE_REQUIRED = 0x00000040

    def __init__(self, log=None):
        self.on = False
        self.log = log

    def set(self, want):
        if want == self.on or os.name != "nt":
            self.on = want
            return
        try:
            import ctypes
            flags = self.ES_CONTINUOUS
            if want:
                flags |= self.ES_SYSTEM_REQUIRED | self.ES_AWAYMODE_REQUIRED
            ok = ctypes.windll.kernel32.SetThreadExecutionState(flags)
            if not ok and want:  # away mode unsupported on some systems
                ok = ctypes.windll.kernel32.SetThreadExecutionState(self.ES_CONTINUOUS | self.ES_SYSTEM_REQUIRED)
            self.on = want
            if self.log:
                self.log.info("keep-awake %s (ok=%s)", "on" if want else "off", bool(ok))
        except Exception as e:
            if self.log:
                self.log.warning("keep-awake failed: %r", e)
