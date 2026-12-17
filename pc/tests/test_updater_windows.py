"""CI-only (Windows): simulate an in-app update against a dummy process and check the swap works."""
import os
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from podlite.core import updater  # noqa: E402

d = tempfile.mkdtemp()
app = os.path.join(d, "app")
staged = os.path.join(d, "new", "PodLite")
os.makedirs(app)
os.makedirs(os.path.join(staged, "_internal"))
open(os.path.join(app, "PodLite.exe"), "w").write("old")
open(os.path.join(app, "mpv.exe"), "w").write("keep me")
open(os.path.join(staged, "PodLite.exe"), "w").write("new")
open(os.path.join(staged, "_internal", "lib.txt"), "w").write("new lib")

dummy = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(3)"])  # stands in for PodLite
updater.sys.executable = os.path.join(app, "PodLite.exe")
updater.os.getpid = lambda: dummy.pid
updater.launch_swap_and_restart(staged, d)

log = os.path.join(d, "logs", "update.log")
for _ in range(40):
    time.sleep(1)
    if os.path.exists(log) and "update done" in open(log, encoding="utf-8", errors="replace").read():
        break
print(open(log, encoding="utf-8", errors="replace").read())
assert open(os.path.join(app, "PodLite.exe")).read() == "new", "exe not replaced"
assert open(os.path.join(app, "_internal", "lib.txt")).read() == "new lib", "folder not copied"
assert open(os.path.join(app, "mpv.exe")).read() == "keep me", "mpv.exe was lost"
print("updater swap OK")
