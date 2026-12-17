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


def app_dir_writable():
    d = os.path.dirname(sys.executable)
    test = os.path.join(d, ".podlite-write-test")
    try:
        with open(test, "w") as f:
            f.write("x")
        os.remove(test)
        return True
    except OSError:
        return False


def launch_swap_and_restart(staged, data_dir):
    """Starts a hidden helper that waits for PodLite to exit (force-closing it after ~20s),
    copies the new files over the app folder (keeping extras such as mpv.exe), restarts PodLite,
    and logs every step to <data>/logs/update.log."""
    app_dir = os.path.dirname(sys.executable)
    if not app_dir_writable():
        raise PermissionError(f"PodLite can't write to its folder:\n{app_dir}\n\n"
                              "Move the PodLite folder somewhere you own (e.g. Documents or Desktop) and try again.")
    exe = os.path.join(app_dir, "PodLite.exe")
    log = os.path.join(data_dir, "logs", "update.log")
    os.makedirs(os.path.dirname(log), exist_ok=True)
    pid = os.getpid()
    bat = os.path.join(os.path.dirname(staged), "apply-update.bat")
    with open(bat, "w", encoding="utf-8") as f:
        f.write(f"""@echo off
setlocal
set LOG="{log}"
echo [%date% %time%] update start: pid {pid} >> %LOG%
echo   from "{staged}" >> %LOG%
echo   to   "{app_dir}" >> %LOG%
set /a n=0
:wait
tasklist /FI "PID eq {pid}" /NH 2>nul | find "{pid}" >nul
if errorlevel 1 goto gone
set /a n+=1
if %n% GEQ 40 (
  echo   still running after 20s, force closing >> %LOG%
  taskkill /PID {pid} /F >> %LOG% 2>&1
  ping -n 3 127.0.0.1 >nul
  goto gone
)
ping -n 2 127.0.0.1 >nul
goto wait
:gone
echo   old app closed, copying >> %LOG%
robocopy "{staged}" "{app_dir}" /E /R:10 /W:1 /NFL /NDL /NJH /NP >> %LOG% 2>&1
if errorlevel 8 (
  echo   COPY FAILED with code %errorlevel% >> %LOG%
) else (
  echo   copy ok >> %LOG%
)
echo   restarting >> %LOG%
start "" "{exe}"
echo [%date% %time%] update done >> %LOG%
""")
    flags = 0x00000008 | 0x00000200 | 0x08000000      # DETACHED_PROCESS | NEW_PROCESS_GROUP | NO_WINDOW
    try:
        subprocess.Popen(["cmd.exe", "/c", bat], creationflags=flags | 0x01000000,   # + BREAKAWAY_FROM_JOB
                         close_fds=True, cwd=os.path.dirname(staged))
    except OSError:
        subprocess.Popen(["cmd.exe", "/c", bat], creationflags=flags, close_fds=True, cwd=os.path.dirname(staged))
