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

    def q(p):  # PowerShell single-quoted literal
        return "'" + p.replace("'", "''") + "'"
    ps1 = os.path.join(os.path.dirname(staged), "apply-update.ps1")
    with open(ps1, "w", encoding="utf-8-sig") as f:
        f.write(f"""$ErrorActionPreference = 'Continue'
$log = {q(log)}
function L($m) {{ Add-Content -LiteralPath $log -Value ("[" + (Get-Date -Format s) + "] " + $m) }}
L "update start: waiting for pid {pid}"
L ("  from " + {q(staged)})
L ("  to   " + {q(app_dir)})
try {{ Wait-Process -Id {pid} -Timeout 20 -ErrorAction Stop }} catch {{ }}
if (Get-Process -Id {pid} -ErrorAction SilentlyContinue) {{
  L "  still running after 20s, force closing"
  Stop-Process -Id {pid} -Force -ErrorAction SilentlyContinue
  Start-Sleep -Seconds 2
}}
L "  old app closed, copying"
$out = & robocopy {q(staged)} {q(app_dir)} /E /IS /IT /R:10 /W:1 /NFL /NDL /NJH /NP 2>&1
$code = $LASTEXITCODE
Add-Content -LiteralPath $log -Value $out
if ($code -ge 8) {{ L ("  COPY FAILED, robocopy code " + $code) }} else {{ L ("  copy ok (robocopy code " + $code + ")") }}
L "  restarting"
try {{ Start-Process -FilePath {q(exe)} -WorkingDirectory {q(app_dir)} }} catch {{ L ("  restart failed: " + $_) }}
L "update done"
""")
    args = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
            "-WindowStyle", "Hidden", "-File", ps1]
    flags = 0x08000000 | 0x00000200                      # CREATE_NO_WINDOW | NEW_PROCESS_GROUP
    kw = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
              close_fds=True, cwd=os.path.dirname(staged))
    try:
        subprocess.Popen(args, creationflags=flags | 0x01000000, **kw)   # + BREAKAWAY_FROM_JOB
    except OSError:
        subprocess.Popen(args, creationflags=flags, **kw)
