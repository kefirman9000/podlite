"""Audio playback by driving a hidden mpv process over its JSON IPC.

One background thread owns the connection and does strict request/response
(never a concurrent read and write on the same handle, which deadlocks on
Windows named pipes). Status is polled twice a second and delivered via
callbacks from that thread — UI code must marshal them to its own thread.
"""
import json
import os
import queue
import shutil
import socket
import subprocess
import tempfile
import sys
import threading
import time
import uuid


def _windows_path_dirs():
    """PATH as currently saved in the registry (a winget install updates it, but running apps don't see it)."""
    dirs = []
    try:
        import winreg
        for root, key in ((winreg.HKEY_CURRENT_USER, r"Environment"),
                          (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment")):
            try:
                with winreg.OpenKey(root, key) as k:
                    val, _ = winreg.QueryValueEx(k, "Path")
                    dirs += [os.path.expandvars(d) for d in val.split(";") if d]
            except OSError:
                pass
    except ImportError:
        pass
    return dirs


def find_mpv(configured=""):
    """Bundled copy first, then every common install location (winget, scoop, choco, installers, PATH)."""
    import glob
    cands = []
    if configured:
        cands.append(configured)
    here = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else sys.argv[0]))
    exe = "mpv.exe" if os.name == "nt" else "mpv"
    cands += [os.path.join(here, exe), os.path.join(here, "mpv", exe), os.path.join(here, "_internal", exe)]
    w = shutil.which("mpv")
    if w:
        cands.append(w)
    if os.name == "nt":
        env = os.environ.get
        local, pf, pf86 = env("LOCALAPPDATA", ""), env("ProgramFiles", ""), env("ProgramFiles(x86)", "")
        home = os.path.expanduser("~")
        cands += [os.path.join(local, "Microsoft", "WinGet", "Links", exe),
                  os.path.join(pf, "MPV Player", exe), os.path.join(pf, "mpv", exe), os.path.join(pf86, "mpv", exe),
                  os.path.join(local, "Programs", "mpv", exe), os.path.join(local, "mpv", exe),
                  os.path.join(home, "scoop", "shims", exe), os.path.join(home, "scoop", "apps", "mpv", "current", exe),
                  os.path.join(env("ChocolateyInstall", r"C:\ProgramData\chocolatey"), "bin", exe),
                  os.path.join(pf, "mpv.net", exe)]
        cands += [os.path.join(d, exe) for d in _windows_path_dirs()]
        cands += sorted(glob.glob(os.path.join(local, "Microsoft", "WinGet", "Packages", "*mpv*", "**", exe),
                                  recursive=True))
    for c in cands:
        if c and os.path.isfile(c):
            return c
    return ""


class _Conn:
    def __init__(self, path):
        self.path = path
        self.buf = b""
        if os.name == "nt":
            self.f = open(path, "r+b", buffering=0)
            self.sock = None
        else:
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.connect(path)
            self.f = None

    def send(self, obj):
        data = (json.dumps(obj) + "\n").encode()
        if self.sock:
            self.sock.sendall(data)
        else:
            self.f.write(data)

    def readline(self):
        while b"\n" not in self.buf:
            chunk = self.sock.recv(65536) if self.sock else self.f.read(65536)
            if not chunk:
                raise ConnectionError("mpv closed")
            self.buf += chunk
        line, self.buf = self.buf.split(b"\n", 1)
        return line

    def close(self):
        try:
            (self.sock or self.f).close()
        except Exception:
            pass


class Player:
    POLL = 0.5

    def __init__(self, mpv_path="", on_status=None, on_finished=None, on_error=None, on_died=None, log=None,
                 wid=None):
        self.mpv_path = mpv_path
        self.on_status = on_status or (lambda st: None)
        self.on_finished = on_finished or (lambda: None)
        self.on_error = on_error or (lambda msg: None)
        self.on_died = on_died or (lambda msg: None)
        self.wid = wid               # native window id to draw video into (embedded video)
        self.hover = False
        self.has_video = False
        self._need_tracks = False
        self.log = log
        self.proc = None
        self.conn = None
        self.cmds = queue.Queue()
        self.thread = None
        self.stopping = False
        self.req = 0
        self.loaded = False          # a file is loaded (or loading)
        self.pending_seek = 0.0
        self.viz_on = False
        self.level = None            # (left, right, peak) 0..1, updated ~15x/s while the visualizer is on
        self.status = {"pos": 0.0, "dur": 0.0, "paused": True, "idle": True, "speed": 1.0, "volume": 100}

    # ---------- lifecycle ----------
    def start(self):
        exe = find_mpv(self.mpv_path)
        if not exe:
            raise FileNotFoundError("mpv (the audio engine) was not found.")
        name = "podlite-" + uuid.uuid4().hex[:10]
        if os.name == "nt":
            ipc = r"\\.\pipe" + "\\" + name
        else:
            ipc = os.path.join(tempfile.gettempdir(), name + ".sock")
        conf = os.path.join(tempfile.gettempdir(), "podlite-mpv-input.conf")
        with open(conf, "w") as f:
            # closing the video window (or q) just hides video; audio keeps playing
            f.write("CLOSE_WIN set vid no\nq set vid no\nQ set vid no\np cycle ontop\nMBTN_LEFT_DBL ignore\n")
        args = [exe, "--idle=yes", "--vid=no", "--force-window=no", "--no-terminal",
                "--input-conf=" + conf, "--title=PodLite video", "--autofit-larger=60%x60%",
                "--keepaspect-window=yes", "--hwdec=auto-safe", "--cursor-autohide=900",
                "--osc=yes", "--script-opts=osc-layout=bottombar,osc-hidetimeout=900,osc-fadeduration=150,"
                             "osc-scalewindowed=1.25,osc-vidscale=no,osc-deadzonesize=0,osc-minmousemove=1",
                "--keep-open=no", "--audio-display=no", "--cache=yes", "--demuxer-max-bytes=32MiB",
                "--input-ipc-server=" + ipc, "--msg-level=all=no", "--ytdl=no",
                "--network-timeout=30",
                "--stream-lavf-o=reconnect=1,reconnect_streamed=1,reconnect_on_network_error=1,reconnect_delay_max=30"]
        if self.wid:
            args.append(f"--wid={int(self.wid)}")
        args += os.environ.get("PODLITE_MPV_ARGS", "").split()  # e.g. "--ao=null" for testing
        flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
        self.proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, creationflags=flags)
        deadline = time.time() + 8
        last = None
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError("mpv exited immediately (code %s)" % self.proc.returncode)
            try:
                self.conn = _Conn(ipc)
                break
            except OSError as e:
                last = e
                time.sleep(0.1)
        if not self.conn:
            raise RuntimeError(f"could not connect to mpv: {last}")
        self.exe = exe
        if self.log:
            self.log.info("mpv started: %s (pid %s)", exe, self.proc.pid)
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def shutdown(self):
        self.stopping = True
        try:
            self.cmds.put(("quit", None))
            if self.thread:
                self.thread.join(timeout=2)
        except Exception:
            pass
        if self.conn:
            self.conn.close()
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=2)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass

    # ---------- public commands (any thread) ----------
    def load(self, url, start=0.0, speed=None, video=False):
        self.cmds.put(("load", (url, float(start or 0), speed, video)))

    def set_video(self, on):
        self.cmds.put(("cmd", ["set_property", "vid", "auto" if on else "no"]))

    def toggle_fullscreen(self):
        self.cmds.put(("cmd", ["cycle", "fullscreen"]))

    def toggle_pause(self):
        self.cmds.put(("cmd", ["cycle", "pause"]))

    def set_pause(self, paused):
        self.cmds.put(("cmd", ["set_property", "pause", bool(paused)]))

    def seek_rel(self, secs):
        self.cmds.put(("cmd", ["seek", secs, "relative"]))

    def seek_abs(self, secs):
        self.cmds.put(("cmd", ["seek", max(0, secs), "absolute"]))

    def set_speed(self, speed):
        self.cmds.put(("cmd", ["set_property", "speed", float(speed)]))

    def set_volume(self, vol):
        self.cmds.put(("cmd", ["set_property", "volume", float(vol)]))

    def stop(self):
        self.cmds.put(("stop", None))

    def set_viz(self, on):
        self.viz_on = bool(on)
        if on:
            self.cmds.put(("cmd", ["af", "add", "@viz:lavfi=[astats=metadata=1:reset=1:measure_overall=Peak_level]"]))
        else:
            self.cmds.put(("cmd", ["af", "remove", "@viz"]))
            self.level = None

    def _read_level(self):
        md = self._get("af-metadata/viz", None)
        if not isinstance(md, dict):
            self.level = None
            return

        def lin(key):
            try:
                return max(0.0, min(1.0, (float(md.get(key, "-90")) + 50.0) / 50.0))
            except ValueError:
                return 0.0
        left = lin("lavfi.astats.1.RMS_level")
        right = lin("lavfi.astats.2.RMS_level") if "lavfi.astats.2.RMS_level" in md else left
        self.level = (left, right, lin("lavfi.astats.Overall.Peak_level"))

    def alive(self):
        return bool(self.proc and self.proc.poll() is None and self.thread and self.thread.is_alive())

    # ---------- worker ----------
    def _request(self, command):
        self.req += 1
        rid = self.req
        self.conn.send({"command": command, "request_id": rid})
        while True:
            msg = json.loads(self.conn.readline() or b"{}")
            if "event" in msg:
                self._event(msg)
            elif msg.get("request_id") == rid:
                return msg

    def _get(self, prop, default=None):
        r = self._request(["get_property", prop])
        return r.get("data", default) if r.get("error") == "success" else default

    def _event(self, msg):
        ev = msg.get("event")
        if self.log and ev in ("file-loaded", "end-file"):
            self.log.info("mpv event %s %s", ev, {k: v for k, v in msg.items() if k != "event"})
        if ev == "file-loaded":
            self._need_tracks = True
            if self.pending_seek > 1:
                # seek inline: we are inside a read loop, so just send — the reply is ignored later
                self.conn.send({"command": ["seek", self.pending_seek, "absolute"]})
            self.pending_seek = 0
        elif ev == "end-file":
            reason = msg.get("reason")
            if reason == "eof" and self.loaded:
                self.loaded = False
                self.on_finished()
            elif reason == "error" and self.loaded:
                self.loaded = False
                self.on_error("Playback error: " + str(msg.get("file_error", "could not play this episode")))

    def _loop(self):
        last_poll = 0.0
        last_level = 0.0
        last_hover = 0.0
        while not self.stopping:
            try:
                try:
                    kind, arg = self.cmds.get(timeout=0.06 if (self.viz_on or self.status.get("video")) else 0.1)
                except queue.Empty:
                    kind = None
                if kind == "quit":
                    try:
                        self.conn.send({"command": ["quit"]})
                    except Exception:
                        pass
                    return
                if kind == "load":
                    url, start, speed, video = arg
                    self.pending_seek = start
                    self.loaded = True
                    self.has_video = False
                    self._request(["set_property", "vid", "auto" if video else "no"])
                    if speed:
                        self._request(["set_property", "speed", float(speed)])
                    self._request(["set_property", "pause", False])
                    self._request(["loadfile", url, "replace"])
                elif kind == "stop":
                    self.loaded = False
                    self._request(["stop"])
                elif kind == "cmd":
                    self._request(arg)
                now = time.time()
                if self.status.get("video") and now - last_hover >= 0.15:
                    last_hover = now
                    mp = self._get("mouse-pos", None)
                    self.hover = bool(mp.get("hover")) if isinstance(mp, dict) else False
                if self.viz_on and now - last_level >= 0.06 and not self.status.get("idle", True) \
                        and not self.status.get("paused", True):
                    last_level = now
                    self._read_level()
                if self._need_tracks:
                    self._need_tracks = False
                    tl = self._get("track-list", []) or []
                    self.has_video = any(t.get("type") == "video" and not t.get("albumart") for t in tl)
                    if self.log:
                        self.log.info("tracks: %s", [(t.get("type"), t.get("codec"), t.get("albumart", False))
                                                     for t in tl])
                if now - last_poll >= self.POLL or kind:
                    last_poll = now
                    st = {
                        "pos": self._get("time-pos", 0.0) or 0.0,
                        "dur": self._get("duration", 0.0) or 0.0,
                        "paused": bool(self._get("pause", True)),
                        "idle": bool(self._get("idle-active", True)),
                        "speed": self._get("speed", 1.0) or 1.0,
                        "volume": self._get("volume", 100) or 100,
                        "buffering": bool(self._get("paused-for-cache", False)),
                        "video": bool(self._get("vo-configured", False)),
                        "has_video": self.has_video,
                    }
                    self.status = st
                    self.on_status(st)
            except (ConnectionError, OSError, ValueError) as e:
                if not self.stopping:
                    code = self.proc.poll() if self.proc else None
                    if self.log:
                        self.log.error("mpv connection lost: %r (mpv exit code %s)", e, code)
                    self.on_died(f"Player stopped unexpectedly ({e}; mpv exit code {code})")
                return
