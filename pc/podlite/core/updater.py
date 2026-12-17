"""Self-update from GitHub Releases (Windows exe builds); source checkouts just get pointed to the page."""
import json
import os
import subprocess
import sys
import tempfile
import zipfile

from . import net

API = "https://api.github.com/repos/kefirman9000/podlite/releases/latest"

try:
    from .._build import BUILD  # written by CI
except Exception:
    BUILD = 0


def check():
    """Network call. Returns dict(build, zip_url, page) if a newer build exists, else None."""
    data = json.loads(net.fetch(API)[0].decode("utf-8"))
    tag = data.get("tag_name", "")
    try:
        build = int(tag.replace("build-", ""))
    except ValueError:
        return None
    zips = [a for a in data.get("assets", []) if a.get("name", "").startswith("PodLite-windows")
            and a["name"].endswith(".zip")]
    # the small "-update" zip leaves out mpv.exe, which is already installed
    zips.sort(key=lambda a: 0 if "-update-" in a["name"] else 1)
    url = zips[0]["browser_download_url"] if zips else ""
    if build <= BUILD or not url:
        return None
    return {"build": build, "zip_url": url, "page": data.get("html_url", "")}


def can_self_update():
    return os.name == "nt" and getattr(sys, "frozen", False)


def download_and_stage(upd):
    """Network call. Downloads and unzips the new build; returns the staging folder."""
    body = net.fetch(upd["zip_url"], max_bytes=200_000_000)[0]
    tmp = tempfile.mkdtemp(prefix="podlite-update-")
    zpath = os.path.join(tmp, "update.zip")
    with open(zpath, "wb") as f:
        f.write(body)
    out = os.path.join(tmp, "new")
    with zipfile.ZipFile(zpath) as z:
        z.extractall(out)
    for cand in (os.path.join(out, "PodLite"), out):   # zip has a PodLite/ folder (older builds didn't)
        if os.path.isfile(os.path.join(cand, "PodLite.exe")):
            return cand
    raise RuntimeError("update package is missing PodLite.exe")


def launch_swap_and_restart(staged):
    """Starts a helper script that waits for this process to exit, copies the new files over
    the app folder (keeping extra files such as mpv.exe), then restarts PodLite."""
    app_dir = os.path.dirname(sys.executable)
    exe = os.path.join(app_dir, "PodLite.exe")
    bat = os.path.join(os.path.dirname(staged), "apply-update.bat")
    with open(bat, "w", encoding="utf-8") as f:
        f.write(f"""@echo off
:wait
tasklist /FI "PID eq {os.getpid()}" | find "{os.getpid()}" >nul
if not errorlevel 1 (timeout /t 1 /nobreak >nul & goto wait)
robocopy "{staged}" "{app_dir}" /E /R:5 /W:1 /NFL /NDL /NJH /NJS >nul
start "" "{exe}"
""")
    subprocess.Popen(["cmd", "/c", bat], creationflags=0x08000000 | 0x00000008)  # no window, detached
