"""CI-only (Windows): run the real PodLite window, play a generated video, screenshot it."""
import os
import sys
import tempfile
import time
import tkinter as tk

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from podlite.app import App  # noqa: E402
from podlite.core.db import DB  # noqa: E402

out = sys.argv[1]
mpv = os.path.abspath(sys.argv[2])
os.makedirs(out, exist_ok=True)
data = tempfile.mkdtemp()
db = DB(os.path.join(data, "podlite.db"))
db.set("mpv_path", mpv)
pid = db.add_podcast("http://example.invalid/feed", "Video Test Show")
db.store_feed(pid, {"title": "Video Test Show", "author": "CI", "description": "", "link": "", "genres": "",
                    "episodes": [{"guid": "v1", "title": "Test pattern video", "pub_ts": time.time(), "duration": 60,
                                  "audio_url": "av://lavfi:testsrc2=size=640x360:rate=25:duration=60",
                                  "description": "", "link": ""}]})
db.close()
App._chart_daily = lambda self: None
App.check_update = lambda self, manual=False: None
App.refresh_feeds = lambda self, *a, **k: None
root = tk.Tk()
app = App(root, data_dir=data)
result = {}


def dump(img, name):
    """Print a small JPEG as base64 in the log (CI artifacts aren't always downloadable)."""
    import base64
    import io
    im = img.convert("RGB")
    im.thumbnail((700, 700))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=70)
    b = base64.b64encode(buf.getvalue()).decode()
    print(f"IMG-BEGIN {name}", flush=True)
    for i in range(0, len(b), 3000):
        print("IMG " + b[i:i + 3000], flush=True)
    print(f"IMG-END {name}", flush=True)


def shot(name):
    from PIL import ImageGrab
    root.update()
    x, y = root.winfo_rootx(), root.winfo_rooty()
    img = ImageGrab.grab(bbox=(x, y, x + root.winfo_width(), y + root.winfo_height()))
    img.save(os.path.join(out, name + ".png"))
    dump(img, name)
    return img


def start():
    eid = app.db.episodes_for(pid)[0]["id"]
    app.play(eid)
    root.after(6000, check)


def check():
    st = app.pb.status
    result["status"] = st
    result["shown"] = app.video_shown
    shot("1-docked")
    vb = app.video_surface
    from PIL import ImageGrab
    x, y = vb.winfo_rootx(), vb.winfo_rooty()
    crop = ImageGrab.grab(bbox=(x, y, x + vb.winfo_width(), y + vb.winfo_height()))
    px = list(crop.convert("L").resize((64, 36)).tobytes())
    result["video_brightness"] = sum(px) / max(1, len(px))
    app.toggle_pip()
    root.after(2500, pip)


def pip():
    from PIL import ImageGrab
    full = ImageGrab.grab()
    full.save(os.path.join(out, "2-pip-fullscreen.png"))
    dump(full, "2-pip-fullscreen")
    app.toggle_pip()
    root.after(1500, done)


def done():
    shot("3-docked-again")
    print("RESULT", result, flush=True)
    with open(os.path.join(out, "result.txt"), "w") as f:
        f.write(repr(result))
    for fn in os.listdir(os.path.join(data, "logs")):
        print("LOG", fn, open(os.path.join(data, "logs", fn), encoding="utf-8", errors="replace").read()[-4000:],
              flush=True)
        with open(os.path.join(data, "logs", fn), encoding="utf-8", errors="replace") as src, \
                open(os.path.join(out, fn), "w", encoding="utf-8") as dst:
            dst.write(src.read())
    app.quit()


root.after(1500, start)
root.mainloop()
