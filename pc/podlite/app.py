"""PodLite — a lightweight, keyboard-friendly, text-first podcast player (Tkinter)."""
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from tkinter import filedialog, messagebox, simpledialog, ttk

from .core import backup, charts, directory, feeds, opml, radio, schedule, updater
from .core.db import DB, UP_NEXT_ID, default_data_dir
from .core.downloads import Downloads
from .core.diagnostics import VERSION, KeepAwake, bug_summary, make_bug_report, setup_logging
from .core.playback import Playback
from .core.player import Player, find_mpv

FEED_MAX_AGE = 3600          # refresh feeds older than this on start / periodically
PERIODIC_REFRESH_MS = 2 * 3600 * 1000
CHART_CHECK_MS = 3600 * 1000


def fmt_time(s):
    s = int(s or 0)
    h, r = divmod(s, 3600)
    m, s = divmod(r, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def fmt_date(ts):
    if not ts:
        return ""
    d = datetime.fromtimestamp(ts)
    return d.strftime("%b %d") if d.year == datetime.now().year else d.strftime("%Y-%m-%d")


def _hex(c):
    c = c.lstrip("#")
    return tuple(int(c[i:i + 2], 16) for i in (0, 2, 4))


def _mix(a, b, t):
    return tuple(round(x + (y - x) * t) for x, y in zip(a, b))


def ink_on(color):
    """Black or white, whichever reads better on `color`."""
    r, g, b = _hex(color)
    return "#000000" if (0.299 * r + 0.587 * g + 0.114 * b) > 150 else "#ffffff"


def _png(w, h, pixels):
    """Encode rows of RGB tuples as a PNG (stdlib only) and return base64 for tk.PhotoImage."""
    import base64
    import struct
    import zlib
    raw = b"".join(b"\x00" + bytes(v for px in row for v in px) for row in pixels)

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))
    return base64.b64encode(png)


def render_aa(size, bg, layers, ss=4):
    """Supersampled shape renderer. layers: [(color, inside(x, y) -> bool)] in unit coords 0..1."""
    bgc = _hex(bg)
    cols = [(_hex(c), f) for c, f in layers]
    rows = []
    n = ss * ss
    for py in range(size):
        row = []
        for px in range(size):
            col = bgc
            for c, inside in cols:
                hit = 0
                for sy in range(ss):
                    y = (py + (sy + 0.5) / ss) / size
                    for sx in range(ss):
                        if inside((px + (sx + 0.5) / ss) / size, y):
                            hit += 1
                if hit:
                    col = _mix(col, c, hit / n)
            row.append(col)
        rows.append(row)
    return tk.PhotoImage(data=_png(size, size, rows))


def _circle(cx, cy, r):
    return lambda x, y: (x - cx) ** 2 + (y - cy) ** 2 <= r * r


def _rrect(x0, y0, x1, y1, r):
    def f(x, y):
        if not (x0 <= x <= x1 and y0 <= y <= y1):
            return False
        cx = min(max(x, x0 + r), x1 - r)
        cy = min(max(y, y0 + r), y1 - r)
        return (x - cx) ** 2 + (y - cy) ** 2 <= r * r
    return f


def _tri(ax, ay, bx, by, cx, cy):
    def f(x, y):
        d1 = (x - bx) * (ay - by) - (ax - bx) * (y - by)
        d2 = (x - cx) * (by - cy) - (bx - cx) * (y - cy)
        d3 = (x - ax) * (cy - ay) - (cx - ax) * (y - ay)
        neg = d1 < 0 or d2 < 0 or d3 < 0
        pos = d1 > 0 or d2 > 0 or d3 > 0
        return not (neg and pos)
    return f


class RoundButton(tk.Label):
    """Antialiased circular play/pause button (pre-rendered images, so it stays crisp and cheap)."""

    def __init__(self, parent, size, color, bg, command, ink=None):
        super().__init__(parent, bg=bg, bd=0, cursor="hand2")
        self.size, self.bg_color, self.playing, self.hover, self.ink = size, bg, False, False, ink
        self.bind("<Button-1>", lambda e: command())
        self.bind("<Enter>", lambda e: self._hov(True))
        self.bind("<Leave>", lambda e: self._hov(False))
        self.recolor(color)

    def recolor(self, color):
        hov = "#%02x%02x%02x" % _mix(_hex(color), (255, 255, 255), 0.18)
        ink = self.ink or ink_on(color)
        circle = _circle(0.5, 0.5, 0.48)
        play = _tri(0.40, 0.30, 0.40, 0.70, 0.72, 0.50)
        bars = lambda x, y: _rrect(0.35, 0.31, 0.45, 0.69, 0.03)(x, y) or _rrect(0.55, 0.31, 0.65, 0.69, 0.03)(x, y)
        self.imgs = {(pl, hv): render_aa(self.size, self.bg_color, [(hov if hv else color, circle),
                                                                    (ink, bars if pl else play)])
                     for pl in (False, True) for hv in (False, True)}
        self._draw()

    def _hov(self, h):
        self.hover = h
        self._draw()

    def set_playing(self, playing):
        if playing != self.playing:
            self.playing = playing
            self._draw()

    def _draw(self):
        self.configure(image=self.imgs[(self.playing, self.hover)])


class SlimBar(tk.Canvas):
    """Thin progress/volume line with a knob that appears on hover."""

    def __init__(self, parent, color, track, bg, width=200, maximum=1.0, on_drag=None, on_release=None,
                 knob="#ffffff"):
        super().__init__(parent, height=16, width=width, bg=bg, highlightthickness=0, bd=0, cursor="hand2")
        self.color, self.track, self.maximum, self.value = color, track, maximum, 0.0
        self.knob = render_aa(14, bg, [(knob, _circle(0.5, 0.5, 0.45))])
        self.on_drag, self.on_release, self.hover, self.drag = on_drag, on_release, False, False
        self.bind("<Configure>", lambda e: self._draw())
        self.bind("<Enter>", lambda e: self._set_hover(True))
        self.bind("<Leave>", lambda e: self._set_hover(False))
        self.bind("<ButtonPress-1>", self._press)
        self.bind("<B1-Motion>", self._move)
        self.bind("<ButtonRelease-1>", self._release)

    def _set_hover(self, h):
        self.hover = h
        self._draw()

    def _val_at(self, x):
        w = max(1, self.winfo_width() - 12)
        return max(0.0, min(1.0, (x - 6) / w)) * self.maximum

    def _press(self, e):
        self.drag = True
        self._move(e)

    def _move(self, e):
        self.value = self._val_at(e.x)
        self._draw()
        if self.on_drag:
            self.on_drag(self.value)

    def _release(self, e):
        self.drag = False
        self.value = self._val_at(e.x)
        self._draw()
        if self.on_release:
            self.on_release(self.value)

    def set(self, v):
        if not self.drag:
            self.value = float(v)
            self._draw()

    def get(self):
        return self.value

    def _draw(self):
        self.delete("all")
        w, h = self.winfo_width(), int(self.cget("height"))
        y = h // 2
        x0, x1 = 6, max(7, w - 6)
        frac = 0 if not self.maximum else max(0.0, min(1.0, self.value / self.maximum))
        xm = x0 + (x1 - x0) * frac
        th = 4 if (self.hover or self.drag) else 3
        self.create_line(x0, y, x1, y, fill=self.track, width=th, capstyle="round")
        self.create_line(x0, y, xm, y, fill=self.color, width=th, capstyle="round")
        if self.hover or self.drag:
            self.create_image(xm, y, image=self.knob)


class Visualizer(tk.Canvas):
    """Tiny level-reactive bar visualizer. Animates only while audio is playing (else idles at ~2 checks/s)."""
    BARS = 28

    def __init__(self, parent, color, bg, get_level, is_playing, width=190, height=28):
        super().__init__(parent, width=width, height=height, bg=bg, highlightthickness=0, bd=0)
        self.color, self.get_level, self.is_playing = color, get_level, is_playing
        self.h = height
        self.vals = [0.0] * self.BARS
        bw = width / self.BARS
        self.ids = [self.create_rectangle(i * bw + 1, height, (i + 1) * bw - 1, height, fill=color, width=0)
                    for i in range(self.BARS)]
        import random
        self.rnd = random.Random(7)
        self.phase = 0.0
        self.job = None
        self._tick()

    def stop(self):
        if self.job:
            self.after_cancel(self.job)
            self.job = None

    def _tick(self):
        import math
        playing = self.is_playing()
        lv = self.get_level() if playing else None
        if lv:
            l, r, peak = lv
            self.phase += 0.35
            for i in range(self.BARS):
                x = i / (self.BARS - 1)
                side = l * (1 - x) + r * x               # stereo balance across the bar row
                wave = 0.55 + 0.45 * math.sin(self.phase + i * 0.7) * math.cos(self.phase * 0.37 + i * 0.23)
                target = max(0.03, side * wave * (0.75 + 0.5 * self.rnd.random()) + (peak - side) * 0.3 * (x < 0.3))
                v = self.vals[i]
                self.vals[i] = target if target > v else v * 0.82 + target * 0.18   # fast attack, slow fall
        else:
            self.vals = [v * 0.8 for v in self.vals]
        for i, v in enumerate(self.vals):
            x0, _, x1, _ = self.coords(self.ids[i])
            hgt = max(2, min(self.h, v * self.h))
            self.coords(self.ids[i], x0, self.h - hgt, x1, self.h)
            self.itemconfigure(self.ids[i], fill=self.color)
        busy = playing or any(v > 0.02 for v in self.vals)
        self.job = self.after(40 if busy else 500, self._tick)


class NullPlayer:
    """Stands in when mpv is missing so browsing still works."""
    status = {}
    level = None

    def __getattr__(self, name):
        return lambda *a, **k: None

    def alive(self):
        return False


class App:
    def __init__(self, root, data_dir=None):
        self.root = root
        self.data_dir = data_dir or default_data_dir()
        os.makedirs(self.data_dir, exist_ok=True)
        self.log, self.log_path = setup_logging(self.data_dir)
        self.db = DB(os.path.join(self.data_dir, "podlite.db"))
        self.charts = charts.ChartCache(self.data_dir)
        self.keepawake = KeepAwake(self.log)
        self.ui_q = queue.Queue()
        self.pool = ThreadPoolExecutor(max_workers=4)
        self.view = None              # current nav key
        self.rows = {}                # iid -> row/dict for the main list
        self.dir_results = []
        self.suggest_cache = None
        self.dragging = False
        self.refreshing = 0
        self.player = NullPlayer()
        self.downloads = Downloads(self.db, self.data_dir, self.log,
                                   on_saved=lambda eid: self.ui_q.put((self._on_saved, (eid,))))
        self.pb = Playback(self.db, self.player, self.log, self.downloads)
        schedule.apply(self.db)        # start in the right mode if the Night Owl schedule says so

        root.title("PodLite")
        root.geometry(self.db.get("geometry") or "1120x720")
        root.minsize(900, 520)
        self._build()
        self._dark_titlebar()
        self._bind_keys()
        self.start_player()
        self.reload_nav()
        self.select_nav("new")
        root.after(50, self._pump)
        root.after(800, lambda: self.refresh_feeds(stale_only=True))
        root.after(PERIODIC_REFRESH_MS, self._periodic_refresh)
        root.after(5000, self._chart_daily)
        root.after(30_000, self._night_tick)
        target = self.db.get("updating_to")
        if target and updater.can_self_update():
            self.db.set("updating_to", "")
            if updater.BUILD >= int(target):
                self.log.info("updated to build %s", updater.BUILD)
                root.after(1200, lambda: self.set_status(f"Updated to build {updater.BUILD} ✓"))
            else:
                self.log.error("update to %s did not apply (still %s)", target, updater.BUILD)
                root.after(1200, lambda: messagebox.showwarning(
                    "Update didn't apply", f"PodLite is still build {updater.BUILD}. "
                    "Use ⋯ → Bug report and copy it to Claude — it includes the update log."))
        if time.time() - float(self.db.get("last_update_check") or 0) > 12 * 3600:
            root.after(4000, lambda: self.check_update(manual=False))
        root.protocol("WM_DELETE_WINDOW", self.quit)

    # ================= UI construction =================
    def _build(self):
        self._theme()
        B, P = self.BG, self.PANEL

        # ----- top bar: search + status + ⋯ menu -----
        top = ttk.Frame(self.root, padding=(14, 12, 14, 8))
        top.pack(fill="x")
        ttk.Label(top, text="PodLite", style="Brand.TLabel", font=(self.f_norm[0], 14, "bold")).pack(side="left", padx=(2, 18))
        sf = ttk.Frame(top, style="Field.TFrame", padding=(10, 0, 4, 0))
        sf.pack(side="left", fill="x", expand=True)
        ttk.Label(sf, text="⌕", style="FieldIcon.TLabel").pack(side="left")
        self.search_var = tk.StringVar()
        self.search_entry = ttk.Entry(sf, textvariable=self.search_var, style="Search.TEntry")
        self.search_entry.pack(side="left", fill="x", expand=True, ipady=4)
        self.search_entry.bind("<Return>", lambda e: self.search_podcasts())
        self.search_entry.bind("<Control-Return>", lambda e: self.search_library())
        hint = ttk.Label(sf, text="Search podcasts, radio, or paste a feed URL",
                         style="Hint.TLabel")
        hint.place(x=30, rely=0.5, anchor="w")
        hint.bind("<Button-1>", lambda e: self.search_entry.focus_set())
        self.search_var.trace_add("write", lambda *a: hint.place_forget() if self.search_var.get()
                                  else hint.place(x=30, rely=0.5, anchor="w"))
        self.viz_holder = ttk.Frame(top)
        self.viz_holder.pack(side="left", padx=(14, 0))
        self.viz = None
        if self.db.get("viz") == "1":
            self.root.after(300, lambda: self.toggle_viz(force=True))
        self.status_var = tk.StringVar(value="")
        ttk.Label(top, textvariable=self.status_var, width=40, anchor="e", style="Sub.TLabel").pack(side="left", padx=(12, 6))
        ttk.Button(top, text="⋯", style="Icon.TButton", command=self._main_menu).pack(side="left")

        # ----- player bar (packed before the body so it never gets squeezed) -----
        bar = ttk.Frame(self.root, style="Bar.TFrame", padding=(16, 10, 16, 12))
        bar.pack(side="bottom", fill="x")
        bar.columnconfigure(0, weight=1, uniform="side")
        bar.columnconfigure(1, weight=2)
        bar.columnconfigure(2, weight=1, uniform="side")

        nowf = ttk.Frame(bar, style="Bar.TFrame")
        nowf.grid(row=0, column=0, sticky="sw")
        self.nowf = nowf
        # video lives here (bottom-left, above the title); hidden for audio
        self.video_box = tk.Frame(nowf, bg="#000000", width=288, height=162, highlightthickness=0, bd=0)
        self.video_box.pack_propagate(False)
        self.video_surface = tk.Frame(self.video_box, bg="#000000", highlightthickness=0, bd=0)
        self.video_surface.place(relx=0, rely=0, relwidth=1, relheight=1)
        self.video_surface.bind("<Configure>", lambda e: self._fit_video_child())
        # hover tools: a slim row just above the video (native widgets can't sit on top of mpv's surface)
        self.video_tools = tk.Frame(nowf, bg=P)
        self.tool_labels = []
        for label, cmd, tip in (("⧉ PiP", self.toggle_pip, ""), ("⤢ Bigger", self.toggle_video_size, ""),
                                ("⛶ Full screen", self._video_fullscreen, ""), ("✕ Hide", self.hide_video, "")):
            b = tk.Label(self.video_tools, text=label, bg=P, fg=P, font=self.f_small, padx=6, pady=1, cursor="hand2")
            b.bind("<Button-1>", lambda e, c=cmd: c())
            b.bind("<Enter>", lambda e, w=b: w.configure(fg=self.ACCENT))
            b.bind("<Leave>", lambda e, w=b: w.configure(fg=self.TEXT if self._tools_hot else P))
            b.pack(side="left")
            self.tool_labels.append(b)
        self._tools_hot = False
        self._tools_mouse = False
        self.video_tools.bind("<Enter>", lambda e: setattr(self, "_tools_mouse", True))
        self.video_tools.bind("<Leave>", lambda e: setattr(self, "_tools_mouse", False))
        self.video_shown = False
        self.video_big = False
        self.now_title = tk.StringVar(value="Nothing playing")
        self.now_sub = tk.StringVar(value="Pick an episode")
        self.title_lbl = ttk.Label(nowf, textvariable=self.now_title, style="NowTitle.TLabel", width=30)
        self.title_lbl.pack(anchor="w")
        ttk.Label(nowf, textvariable=self.now_sub, style="BarSub.TLabel", width=34).pack(anchor="w")

        mid = ttk.Frame(bar, style="Bar.TFrame")
        mid.grid(row=0, column=1, sticky="ew", padx=16)
        ctl = ttk.Frame(mid, style="Bar.TFrame")
        ctl.pack()
        ttk.Button(ctl, text="⏮", style="Ctl.TButton", command=self.pb_prev).pack(side="left", padx=(0, 10))
        ttk.Button(ctl, text=f"↺ {self.db.get('skip_back')}", style="Ctl.TButton", command=self.pb_back).pack(side="left")
        self.play_btn = RoundButton(ctl, 42, self.ACCENT, P, self.pb_toggle,
                                    ink="#000000" if self.db.get("night_owl") == "1" else None)
        self.play_btn.pack(side="left", padx=14)
        ttk.Button(ctl, text=f"{self.db.get('skip_forward')} ↻", style="Ctl.TButton", command=self.pb_fwd).pack(side="left")
        ttk.Button(ctl, text="⏭", style="Ctl.TButton", command=self.pb_next).pack(side="left", padx=(10, 0))
        prog = ttk.Frame(mid, style="Bar.TFrame")
        prog.pack(fill="x", pady=(6, 0))
        self.pos_var = tk.StringVar(value="0:00")
        self.dur_var = tk.StringVar(value="0:00")
        ttk.Label(prog, textvariable=self.pos_var, width=8, anchor="e", style="BarSub.TLabel").pack(side="left")
        self.scale = SlimBar(prog, self.ACCENT, self.TRACK, P, knob=self.SOFT, on_drag=lambda v: setattr(self, "dragging", True),
                             on_release=lambda v: self._seek_to(v))
        self.scale.pack(side="left", fill="x", expand=True, padx=8)
        ttk.Label(prog, textvariable=self.dur_var, width=8, anchor="w", style="BarSub.TLabel").pack(side="left")

        rt = ttk.Frame(bar, style="Bar.TFrame")
        rt.grid(row=0, column=2, sticky="e")
        self.speed_var = tk.StringVar(value=f"{float(self.db.get('speed')):.1f}×")
        sp = ttk.Button(rt, textvariable=self.speed_var, style="Chip.TButton", command=self._speed_menu)
        sp.pack(side="left", padx=(0, 6))
        self.video_btn = ttk.Button(rt, style="Chip.TButton", command=self.toggle_video, text="Video: auto")
        self.video_btn.pack(side="left", padx=(0, 6))
        self.pip_on = False
        ttk.Frame(rt, style="Bar.TFrame", width=6).pack(side="left")
        ttk.Label(rt, text="🔈", style="BarSub.TLabel").pack(side="left")
        self.vol = SlimBar(rt, self.SOFT, self.TRACK, P, knob=self.SOFT, width=90, maximum=130,
                           on_drag=lambda v: self.player.set_volume(v),
                           on_release=lambda v: (self.player.set_volume(v), self.db.set("volume", int(v))))
        self.vol.set(float(self.db.get("volume") or 100))
        self.vol.pack(side="left", padx=(4, 0))

        # ----- body: sidebar | list -----
        body = ttk.Frame(self.root)
        body.pack(fill="both", expand=True)
        navf = ttk.Frame(body, style="Side.TFrame", padding=(8, 6, 0, 6), width=230)
        navf.pack(side="left", fill="y")
        navf.pack_propagate(False)
        self.nav = ttk.Treeview(navf, show="tree", selectmode="browse", style="Nav.Treeview")
        self.nav.column("#0", width=220)
        self.nav.pack(fill="both", expand=True)
        self.nav.tag_configure("hdr", foreground=self.SUB, font=self.f_small)
        self.nav.bind("<<TreeviewSelect>>", lambda e: self._nav_changed())
        self.nav.bind("<<TreeviewClose>>", lambda e: self.root.after_idle(
            lambda: [self.nav.item(k, open=True) for k in ("h:pl", "h:pod") if self.nav.exists(k)]))
        self.nav.bind("<Button-3>", self._nav_menu)
        self.nav.bind("<MouseWheel>", lambda e: self.nav.yview_scroll(int(-e.delta / 120), "units"))

        right = ttk.Frame(body, padding=(22, 10, 14, 10))
        right.pack(side="left", fill="both", expand=True)
        head = ttk.Frame(right)
        head.pack(fill="x", pady=(0, 8))
        self.title_var = tk.StringVar()
        ttk.Label(head, textvariable=self.title_var, style="Title.TLabel",
                  font=(self.f_norm[0], 17, "bold")).pack(side="left")
        self.toolbar = ttk.Frame(head)
        self.toolbar.pack(side="right")
        lf = ttk.Frame(right)
        lf.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(lf, selectmode="extended", show="tree")
        sb2 = ttk.Scrollbar(lf, command=self.tree.yview, style="Slim.Vertical.TScrollbar")
        self.tree.configure(yscrollcommand=sb2.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb2.pack(side="left", fill="y")
        self.tree.tag_configure("played", foreground=self.SUB)
        self.tree.tag_configure("now", foreground=self.ACCENT, font=self.f_bold)
        self.tree.tag_configure("following", foreground=self.SUB)
        self.tree.tag_configure("odd", background=self.STRIPE)
        self.tree.bind("<Button-1>", self._tree_click)
        self.tree.bind("<Double-1>", lambda e: None if self.tree.identify_column(e.x) == "#4" else self.activate())
        self.tree.bind("<Return>", lambda e: self.activate())
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.show_detail())
        self.tree.bind("<Button-3>", self._list_menu)
        self.detail = tk.Text(right, height=6, wrap="word", relief="flat",
                              background=P, foreground=self.SOFT, insertbackground=self.TEXT,
                              borderwidth=0, highlightthickness=0, font=self.f_norm, padx=14, pady=10)
        self.detail.pack(fill="x", pady=(10, 0))
        self.detail.configure(state="disabled")

    def _main_menu(self):
        m = tk.Menu(self.root, tearoff=False)
        m.add_command(label="Refresh all feeds    F5", command=lambda: self.refresh_feeds(False))
        m.add_command(label="Add feed by URL…", command=self.add_feed_url)
        m.add_separator()
        m.add_command(label="Export backup (for phone/PC)…", command=self.export_backup)
        m.add_command(label="Import backup…", command=self.import_backup)
        m.add_separator()
        m.add_command(label="Import OPML…", command=self.import_opml)
        m.add_command(label="Export OPML…", command=self.export_opml)
        m.add_separator()
        m.add_command(label="Settings…", command=self.settings)
        m.add_cascade(label=f"Sleep timer ({self.sleep_label()})", menu=self._sleep_menu(m))
        m.add_cascade(label="Accent color", menu=self._accent_menu(m))
        m.add_command(label=("✓ " if self.db.get("night_owl") == "1" else "") + "Night Owl mode    Ctrl+L",
                      command=self.toggle_night)
        m.add_command(label=("✓ " if self.db.get("viz") == "1" else "") + "Visualizer", command=self.toggle_viz)
        m.add_command(label="Check for updates", command=lambda: self.check_update(manual=True))
        m.add_command(label="Bug report…", command=self.bug_report)
        m.add_command(label="Open log folder", command=self.open_logs)
        m.add_command(label="Keyboard shortcuts", command=self.show_keys)
        m.add_command(label="About", command=lambda: messagebox.showinfo(
            "PodLite", f"PodLite {VERSION} (build {updater.BUILD})\nLightweight podcast player.\nData: {self.data_dir}"))
        m.add_separator()
        m.add_command(label="Quit", command=self.quit)
        m.tk_popup(self.root.winfo_rootx() + self.root.winfo_width() - 220, self.root.winfo_rooty() + 48)

    def toggle_night(self):
        """Night Owl: pure black, dim red. Rebuilds the window in place; playback keeps going."""
        self.db.set("night_owl", "0" if self.db.get("night_owl") == "1" else "1")
        self._rebuild()

    def _rebuild(self):
        view = self.view
        if self.pip_on:
            self.toggle_pip()
        self.pb.save_position()
        resume = (self.pb.current, self.pb.radio, self.pb.status.get("pos"), self.pb.status.get("paused"))
        try:
            self.player.shutdown()
        except Exception:
            pass
        for w in self.root.winfo_children():
            w.destroy()
        self.viz = None
        self._build()
        self._dark_titlebar()
        self._bind_keys()
        self.reload_nav()
        self.view = view
        if view and self.nav.exists(view):
            self.select_nav(view)
        elif view:
            self.refresh_view()
        self.video_shown = False
        self.start_player()
        cur, rad, pos, paused = resume
        if self.viz:
            self.player.set_viz(True)
        if cur:
            self.pb.play(cur["id"], self.pb.context)
            if paused:
                self.root.after(600, lambda: self.player.set_pause(True))
        elif rad:
            self.pb.play_station(rad)
        self._after_track_change()
        if self.pb.radio and not self.pb.current:
            self.now_title.set(self.pb.radio["name"])
            self.now_sub.set("Radio")

    def set_accent(self, color):
        if not color:
            return
        if self.db.get("night_owl") == "1":
            self.db.set("accent", color)
            self.set_status("Accent applies when Night Owl mode is off")
            return
        self.db.set("accent", color)
        self._theme()
        self.tree.tag_configure("now", foreground=self.ACCENT)
        self.play_btn.recolor(self.ACCENT)
        self.scale.color = self.ACCENT
        self.scale._draw()
        if self.viz:
            self.viz.color = self.ACCENT
        self.nav.tag_configure("hdr", foreground=self.SUB)

    def _accent_menu(self, parent):
        m = tk.Menu(parent, tearoff=False)
        for name, c in self.ACCENTS:
            m.add_command(label=("● " if c == self.ACCENT else "   ") + name, command=lambda c=c: self.set_accent(c))
        m.add_separator()

        def custom():
            from tkinter import colorchooser
            c = colorchooser.askcolor(color=self.ACCENT, title="Accent color")[1]
            self.set_accent(c)
        m.add_command(label="   Custom…", command=custom)
        return m

    def toggle_viz(self, force=False):
        on = True if force else self.db.get("viz") != "1"
        self.db.set("viz", "1" if on else "0")
        if on and not self.viz:
            self.viz = Visualizer(self.viz_holder, self.ACCENT, self.BG, lambda: self.player.level,
                                  lambda: bool(self.pb.status) and not self.pb.status.get("idle")
                                  and not self.pb.status.get("paused"))
            self.viz.pack()
        elif not on and self.viz:
            self.viz.stop()
            self.viz.destroy()
            self.viz = None
        self.player.set_viz(on)

    def _speed_menu(self):
        m = tk.Menu(self.root, tearoff=False)
        for v in (0.8, 0.9, 1.0, 1.1, 1.2, 1.3, 1.5, 1.7, 2.0, 2.5, 3.0):
            m.add_command(label=f"{v:.1f}×", command=lambda v=v: self.pb_speed(v - float(self.db.get("speed") or 1)))
        m.tk_popup(self.root.winfo_pointerx(), self.root.winfo_pointery())

    def _seek_to(self, v):
        self.dragging = False
        self.player.seek_abs(float(v))

    def _dark_titlebar(self):
        if os.name != "nt":
            return
        try:
            import ctypes
            self.root.update_idletasks()
            hwnd = ctypes.windll.user32.GetParent(self.root.winfo_id())
            val = ctypes.c_int(1)
            for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (new / old builds)
                if ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(val), ctypes.sizeof(val)) == 0:
                    break
        except Exception:
            pass

    # ---------- look ----------
    BG, PANEL, FIELD, TEXT, SUB, ACCENT, SEL, LINE = (
        "#121212", "#1b1b1b", "#232323", "#e6e6e6", "#8c8c8c", "#e8743b", "#3a2a22", "#262626")

    ACCENTS = [("Neon green", "#39ff14"), ("Electric blue", "#2ea8ff"), ("Hot pink", "#ff2e88"),
               ("Orange", "#ff7a2e"), ("Purple", "#a259ff"), ("Yellow", "#ffd60a"), ("Red", "#ff3b3b"),
               ("Cyan", "#00e5d4"), ("White", "#f2f2f2")]

    NIGHT = dict(BG="#000000", PANEL="#070303", FIELD="#120606", TEXT="#a33a3a", SUB="#5e2121",
                 LINE="#160606", ACCENT="#c02a2a")

    def _theme(self):
        night = self.db.get("night_owl") == "1"
        for k, v in self.NIGHT.items():
            if night:
                setattr(self, k, v)
            elif k in self.__dict__:
                delattr(self, k)           # back to the class defaults
        if not night:
            self.ACCENT = self.db.get("accent") or "#39ff14"
        self.SEL = "#%02x%02x%02x" % _mix(_hex(self.BG), _hex(self.ACCENT), 0.2)
        self.SOFT = self.TEXT if night else "#cfcfcf"      # control glyphs, chips
        self.TRACK = "#1e0909" if night else "#3a3a3a"     # slider tracks
        self.HINT = self.SUB if night else "#6f6f6f"
        self.HOVER = "#1a0808" if night else "#2e2e2e"
        self.STRIPE = "#0a0404" if night else "#%02x%02x%02x" % _mix(_hex(self.BG), (255, 255, 255), 0.045)
        self.ACCENT_HI = "#%02x%02x%02x" % _mix(_hex(self.ACCENT), (255, 255, 255), 0.35)
        family = "Segoe UI" if os.name == "nt" else "DejaVu Sans"
        self.f_norm = (family, 10)
        self.f_bold = (family, 10, "bold")
        self.f_title = (family, 12, "bold")
        self.f_small = (family, 9)
        r = self.root
        r.configure(background=self.BG)
        r.option_add("*Font", self.f_norm)
        for k, v in (("*Menu.background", self.PANEL), ("*Menu.foreground", self.TEXT),
                     ("*Menu.activeBackground", self.ACCENT), ("*Menu.activeForeground", ink_on(self.ACCENT)),
                     ("*Menu.relief", "flat"), ("*TCombobox*Listbox.background", self.FIELD),
                     ("*TCombobox*Listbox.foreground", self.TEXT),
                     ("*TCombobox*Listbox.selectBackground", self.ACCENT)):
            r.option_add(k, v)
        st = ttk.Style()
        st.theme_use("clam")
        B, P, F, T, S, A = self.BG, self.PANEL, self.FIELD, self.TEXT, self.SUB, self.ACCENT
        st.configure(".", background=B, foreground=T, fieldbackground=F, bordercolor=self.LINE,
                     lightcolor=B, darkcolor=B, troughcolor=F, focuscolor=A, font=self.f_norm,
                     insertcolor=T, selectbackground=A, selectforeground=ink_on(A))
        st.configure("TFrame", background=B)
        st.configure("Bar.TFrame", background=P)
        st.configure("TLabel", background=B, foreground=T)
        st.configure("Sub.TLabel", background=B, foreground=S, font=self.f_small)
        st.configure("Title.TLabel", background=B, foreground=T, font=self.f_title)
        st.configure("Bar.TLabel", background=P, foreground=T)
        st.configure("BarSub.TLabel", background=P, foreground=S, font=self.f_small)
        st.configure("TButton", background=F, foreground=T, borderwidth=0, padding=(10, 5), relief="flat")
        st.map("TButton", background=[("pressed", A), ("active", self.HOVER)])
        st.configure("Bar.TButton", background=P, foreground=T, borderwidth=0, padding=(8, 4))
        st.map("Bar.TButton", background=[("pressed", A), ("active", self.HOVER)])
        st.configure("Play.TButton", background=A, foreground=ink_on(A), borderwidth=0, padding=(12, 4),
                     font=self.f_bold)
        st.map("Play.TButton", background=[("active", self.ACCENT_HI), ("pressed", A)])
        st.configure("TEntry", fieldbackground=F, foreground=T, borderwidth=0, padding=6)
        st.configure("TCombobox", fieldbackground=F, background=F, foreground=T, arrowcolor=S, padding=4)
        st.map("TCombobox", fieldbackground=[("readonly", F)], foreground=[("readonly", T)])
        st.configure("Treeview", background=B, fieldbackground=B, foreground=T, rowheight=28, borderwidth=0,
                     font=self.f_norm)
        st.map("Treeview", background=[("selected", self.SEL)], foreground=[("selected", T if night else "#ffffff")])
        st.configure("Treeview.Heading", background=B, foreground=S, borderwidth=0, relief="flat",
                     font=self.f_small, padding=(4, 4))
        st.map("Treeview.Heading", background=[("active", B)])
        st.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        st.configure("Nav.Treeview", background=P, fieldbackground=P, rowheight=30)
        st.configure("Vertical.TScrollbar", background=F, troughcolor=B, arrowcolor=S, borderwidth=0,
                     gripcount=0, arrowsize=10)
        st.map("Vertical.TScrollbar", background=[("active", "#3a3a3a")])
        st.configure("Horizontal.TScale", background=A, troughcolor="#333333", borderwidth=0,
                     sliderthickness=12, gripcount=0)
        st.configure("TPanedwindow", background=B)
        st.configure("TCheckbutton", background=B, foreground=T)
        big = (self.f_norm[0], 18, "bold")
        st.configure("Brand.TLabel", background=B, foreground=A, font=(self.f_norm[0], 14, "bold"))
        st.configure("Title.TLabel", background=B, foreground=T, font=big)
        st.configure("Field.TFrame", background=F)
        st.configure("FieldIcon.TLabel", background=F, foreground=S, font=(self.f_norm[0], 12))
        st.configure("Hint.TLabel", background=F, foreground=self.HINT)
        st.configure("Search.TEntry", fieldbackground=F, background=F, borderwidth=0, padding=(6, 4))
        st.map("Search.TEntry", fieldbackground=[("focus", F)], bordercolor=[("focus", F)],
               lightcolor=[("focus", F)], darkcolor=[("focus", F)])
        st.layout("Search.TEntry", [("Entry.padding", {"sticky": "nswe", "children": [
            ("Entry.textarea", {"sticky": "nswe"})]})])
        st.configure("Icon.TButton", width=0, background=B, foreground=S, font=(self.f_norm[0], 14), padding=(8, 0),
                     borderwidth=0)
        st.map("Icon.TButton", background=[("active", F)], foreground=[("active", T)])
        st.configure("Link.TButton", width=0, background=B, foreground=A, padding=(6, 2), borderwidth=0)
        st.map("Link.TButton", background=[("active", F)], foreground=[("active", self.ACCENT_HI)])
        st.configure("NowTitle.TLabel", background=P, foreground=T, font=self.f_bold)
        st.configure("Ctl.TButton", width=0, background=P, foreground=self.SOFT, font=(self.f_norm[0], 11), padding=(6, 2),
                     borderwidth=0)
        st.map("Ctl.TButton", background=[("active", P)], foreground=[("active", T), ("pressed", A)])
        st.configure("Chip.TButton", width=0, background=F, foreground=self.SOFT, font=self.f_small, padding=(10, 3),
                     borderwidth=0)
        st.map("Chip.TButton", background=[("active", self.HOVER)], foreground=[("active", T)])
        st.configure("ChipHot.TButton", width=0, background=A, foreground=ink_on(A), font=self.f_small, padding=(10, 3),
                     borderwidth=0)
        st.map("ChipHot.TButton", background=[("active", self.ACCENT_HI)])
        st.configure("ChipOn.TButton", width=0, background=F, foreground=A, font=self.f_small, padding=(10, 3),
                     borderwidth=0)
        st.map("ChipOn.TButton", background=[("active", self.HOVER)])
        st.configure("Side.TFrame", background=P)
        st.configure("Nav.Treeview", background=P, fieldbackground=P, rowheight=32, indent=0,
                     font=(self.f_norm[0], 10))
        st.map("Nav.Treeview", background=[("selected", self.HOVER if night else "#2b2b2b")], foreground=[("selected", A)])
        st.layout("Nav.Treeview.Item", [("Treeitem.padding", {"sticky": "nswe", "children": [
            ("Treeitem.text", {"side": "left", "sticky": ""})]})])
        st.configure("Nav.Treeview.Item", padding=(10, 0))
        st.configure("Slim.Vertical.TScrollbar", background=self.HOVER, troughcolor=B, borderwidth=0,
                     arrowsize=0, width=8)
        st.layout("Slim.Vertical.TScrollbar", [("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [
            ("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]})])
        st.configure("TNotebook", background=B)

    def _bind_keys(self):
        r = self.root

        def guard(fn):
            def h(e):
                if isinstance(e.widget, (tk.Entry, ttk.Entry, tk.Text, ttk.Combobox)) and e.widget is not self.detail:
                    return None
                fn()
                return "break"
            return h

        r.bind_all("<space>", guard(self.pb_toggle))
        r.bind_all("<Left>", guard(self.pb_back))
        r.bind_all("<Right>", guard(self.pb_fwd))
        r.bind_all("<Control-n>", lambda e: self.pb_next())
        r.bind_all("<Control-b>", lambda e: self.pb_prev())
        r.bind_all("<Control-f>", lambda e: (self.search_entry.focus_set(), self.search_entry.select_range(0, "end")))
        r.bind_all("<F5>", lambda e: self.refresh_feeds(False))
        r.bind_all("<Control-l>", lambda e: self.toggle_night())
        r.bind_all("<bracketleft>", guard(lambda: self.pb_speed(-0.1)))
        r.bind_all("<bracketright>", guard(lambda: self.pb_speed(0.1)))
        t = self.tree
        t.bind("q", lambda e: self.add_to(UP_NEXT_ID))
        t.bind("Q", lambda e: self.add_to(UP_NEXT_ID, front=True))
        t.bind("p", lambda e: self._playlist_menu_at_selection())
        t.bind("m", lambda e: self.toggle_played())
        t.bind("f", lambda e: self.follow_selected())
        t.bind("<Delete>", lambda e: self.remove_selected())
        t.bind("<Control-Up>", lambda e: self.move_selected(-1) or "break")
        t.bind("<Control-Down>", lambda e: self.move_selected(1) or "break")

    def show_keys(self):
        messagebox.showinfo("Keyboard shortcuts", "\n".join([
            "Enter / double-click   Play episode, or follow a podcast",
            "Space                  Play / pause",
            "Left / Right           Skip back / forward",
            "Ctrl+N                 Next in queue",
            "Ctrl+B                 Back to the previous episode",
            "[ and ]                Slower / faster",
            "q / Shift+Q            Add to end / front of Up Next",
            "p                      Add to playlist…",
            "m                      Mark played / unplayed",
            "f                      Follow selected podcast",
            "Delete                 Remove from playlist",
            "Ctrl+Up / Ctrl+Down    Reorder playlist",
            "Ctrl+F                 Search",
            "+ / ✓ column           Follow / unfollow (search, charts, discover)",
            "In the video window:   p = toggle on-top, q or close = hide video (audio keeps playing)",
            "F5                     Refresh feeds",
        ]))

    # ================= threading helpers =================
    def bg(self, fn, done=None, err=None):
        def run():
            try:
                res = fn()
            except Exception as e:  # noqa
                self.log.warning("background task failed: %r", e)
                if err:
                    self.ui_q.put((err, (e,)))
                else:
                    self.ui_q.put((self.set_status, (f"Error: {e}",)))
                return
            if done:
                self.ui_q.put((done, (res,)))
        self.pool.submit(run)

    def _pump(self):
        try:
            for _ in range(200):
                fn, args = self.ui_q.get_nowait()
                try:
                    fn(*args)
                except Exception:
                    self.log.exception("UI callback failed")
        except queue.Empty:
            pass
        self.root.after(50, self._pump)

    def set_status(self, text):
        self.status_var.set(text)

    # ================= player =================
    def start_player(self):
        try:
            self.root.update_idletasks()
            p = Player(self.db.get("mpv_path"), wid=self.video_surface.winfo_id(),
                       on_status=lambda st: self.ui_q.put((self._on_status, (st,))),
                       on_finished=lambda: self.ui_q.put((self._on_finished, ())),
                       on_error=lambda m: self.ui_q.put((self._on_play_error, (m,))),
                       on_died=lambda m: self.ui_q.put((self._on_died, (m,))),
                       log=self.log)
            p.start()
            p.set_volume(float(self.db.get("volume") or 100))
            self.player = p
        except Exception as e:
            self.log.error("player start failed: %r", e)
            self.player = NullPlayer()
            self.pb.player = self.player
            self.root.after(300, lambda msg=str(e): self._mpv_missing(msg))
            return
        self.pb.player = self.player

    def _mpv_missing(self, err):
        if messagebox.askyesno(
                "Audio engine needed",
                f"{err}\n\nThe Windows download from GitHub Releases already includes mpv.exe in the PodLite folder. "
                "If you installed mpv yourself, choose Yes to locate mpv.exe.\n\nLocate mpv.exe now?"):
            path = filedialog.askopenfilename(title="Find mpv.exe", filetypes=[("mpv", "mpv.exe mpv"), ("All", "*.*")])
            if path:
                self.db.set("mpv_path", path)
                self.start_player()

    def _on_status(self, st):
        self.pb.on_status(st)
        self._update_video(st)
        playing = not st.get("idle") and not st.get("paused")
        self.keepawake.set(playing and self.pb.current is not None)
        self.play_btn.set_playing(playing)
        if not self.dragging:
            dur = st.get("dur") or 0
            self.scale.maximum = max(1, dur)
            self.scale.set(st.get("pos") or 0)
        self.pos_var.set(fmt_time(st.get("pos")))
        self.dur_var.set("LIVE" if self.pb.radio and not self.pb.current else fmt_time(st.get("dur")))
        if st.get("buffering"):
            self.set_status("Buffering…")

    def _on_finished(self):
        res = self.pb.on_finished()
        if res == "RETRY":
            self._retry()
            return
        if self.sleep_eoe:
            self.sleep_eoe = False
            self.log.info("sleep timer: paused at the end of the episode")
            self.root.after(600, lambda: self.player.set_pause(True))
            self.set_status("Sleep timer: paused")
        self._after_track_change()

    # ================= sleep timer =================
    sleep_at = 0.0      # time.monotonic() when playback pauses; 0 = off
    sleep_eoe = False   # pause when the current episode ends
    SLEEP_FADE = 30.0

    def sleep_label(self):
        if self.sleep_eoe:
            return "end of episode"
        if self.sleep_at:
            return f"{int(max(0, self.sleep_at - time.monotonic()) + 59) // 60} min left"
        return "off"

    def _sleep_menu(self, parent):
        m = tk.Menu(parent, tearoff=False)
        m.add_command(label="Off", command=lambda: self.set_sleep(None))
        for mins, label in ((15, "15 minutes"), (30, "30 minutes"), (45, "45 minutes"), (60, "1 hour"),
                            (90, "1.5 hours"), (120, "2 hours")):
            m.add_command(label=label, command=lambda s=mins * 60: self.set_sleep(s))
        m.add_command(label="End of this episode", command=lambda: self.set_sleep(None, eoe=True))
        m.add_command(label="At a time…", command=self._sleep_at_time)
        return m

    def _sleep_at_time(self):
        t = simpledialog.askstring("Sleep timer", "Pause at (e.g. 1:00 or 23:30)", parent=self.root)
        if not t:
            return
        m = schedule.parse_hhmm(t)
        if m is None:
            messagebox.showwarning("Sleep timer", "Use a time like 1:00 or 23:30.")
            return
        now = datetime.now()
        diff = (m - (now.hour * 60 + now.minute)) % 1440 or 1440
        self.set_sleep(diff * 60 - now.second)

    def set_sleep(self, secs, eoe=False):
        """secs from now (None = off), or pause at the end of this episode."""
        self._sleep_fading = False
        self.player.set_volume(float(self.db.get("volume") or 100))
        self.sleep_eoe = eoe
        self.sleep_at = time.monotonic() + secs if secs else 0.0
        self.log.info("sleep timer: %s", "end of episode" if eoe else f"{secs // 60} min" if secs else "off")
        self.set_status(f"Sleep timer: {self.sleep_label()}")
        if self.sleep_at:
            self.root.after(1000, self._sleep_tick)

    def _sleep_tick(self):
        if not self.sleep_at:
            return
        left = self.sleep_at - time.monotonic()
        playing = bool(self.pb.status) and not self.pb.status.get("idle") and not self.pb.status.get("paused")
        vol = float(self.db.get("volume") or 100)
        if left <= 0:
            self.sleep_at = 0.0
            self._sleep_fading = False
            if playing:
                self.player.set_pause(True)
                self.log.info("sleep timer: paused")
                self.set_status("Sleep timer: paused")
            else:
                self.log.info("sleep timer: ran out while paused")
            self.root.after(1500, lambda: self.player.set_volume(vol))
            return
        if left <= self.SLEEP_FADE and playing:
            self._sleep_fading = True
            self.player.set_volume(vol * left / self.SLEEP_FADE)
        elif getattr(self, "_sleep_fading", False):
            self._sleep_fading = False  # paused during the fade: back to full volume
            self.player.set_volume(vol)
        self.root.after(500 if left <= self.SLEEP_FADE + 1 else 1000, self._sleep_tick)

    def _on_play_error(self, msg):
        self.log.warning("play error: %s", msg)
        self.set_status("Stream error — retrying…")
        self._retry()

    def _retry(self):
        delay = self.pb.resume_after_failure()
        if delay is None:
            self.set_status("Playback failed — skipping")
            nxt = self.pb.next(mark_played=False)
            self._after_track_change()
            if nxt is None:
                self.keepawake.set(False)

    def _on_died(self, msg):
        self.set_status("Player crashed — restarting…")
        self.log.error("player died: %s", msg)

        def restart():
            try:
                self.player.shutdown()
            except Exception:
                pass
            self.start_player()
            if self.pb.current and self.player.alive():
                self.pb.retries = 0
                self.pb.resume_after_failure()
        self.root.after(2000, restart)

    def _after_track_change(self):
        ep = self.pb.current
        if ep or not self.pb.radio:
            self.now_title.set(ep["title"] if ep else "Nothing playing")
            self.now_sub.set(ep["podcast_title"] if ep else "Pick an episode")
        self.refresh_view(keep_selection=True)
        self.reload_nav(keep=True)

    def play(self, eid, context=None):
        if isinstance(self.player, NullPlayer):
            messagebox.showwarning("No audio player", "mpv was not found. Set its path in File → Settings.")
            return
        ep = self.pb.play(eid, context)
        self._after_track_change()
        if ep:
            self.set_status("")

    def pb_toggle(self):
        if not self.pb.current:
            sel = self._sel_episodes()
            if sel:
                self.play(sel[0], self._context())
            else:
                nxt = self.db.next_in_playlist(UP_NEXT_ID, None)
                if nxt:
                    self.play(nxt)
            return
        self.pb.toggle()

    def pb_back(self):
        self.pb.skip_back()

    def pb_fwd(self):
        self.pb.skip_forward()

    def pb_next(self):
        if isinstance(self.player, NullPlayer):
            messagebox.showwarning("No audio player", "mpv was not found. Set its path in File → Settings.")
            return
        if self.pb.radio and not self.pb.current:
            st = self.pb.next_station()
            if st:
                self.play_station(st)
            else:
                self.set_status("Save more stations to favorites (★) to skip between them")
            return
        nxt = self.pb.next(mark_played=True, manual=True)
        self._after_track_change()
        self.set_status("" if nxt or self.pb.radio else "Nothing left to play")

    def pb_prev(self):
        if isinstance(self.player, NullPlayer):
            messagebox.showwarning("No audio player", "mpv was not found. Set its path in File → Settings.")
            return
        if self.pb.radio and not self.pb.current:
            st = self.pb.next_station(-1)
            if st:
                self.play_station(st)
            return
        self.pb.previous()
        self._after_track_change()
        self.set_status("")

    def toggle_video(self):
        on = self.db.get("video") == "0"
        self.db.set("video", "1" if on else "0")
        self.player.set_video(on)
        has = bool(self.pb.status.get("has_video"))
        if on:
            self.set_status("Video on — shows in the bottom-left corner" if has else
                            "Video on — shows automatically for video episodes")
        else:
            self.set_status("Audio only — video won't be decoded")
        self._video_chip(has)

    def _video_chip(self, has):
        on = self.db.get("video") != "0"
        if has and not on:
            text, style = "▣ Show video", "ChipHot.TButton"
        elif has:
            text, style = "▣ Video on", "ChipOn.TButton"
        else:
            text, style = ("Video: auto" if on else "Audio only"), "Chip.TButton"
        if self.video_btn.cget("text") != text:
            self.video_btn.configure(text=text, style=style)

    # ---------- embedded video ----------
    def _update_video(self, st):
        has = bool(st.get("has_video"))
        if has != getattr(self, "_had_video", False):
            self._had_video = has
            if has and self.db.get("video") == "0":
                self.set_status("This episode has video — click ▣ Show video")
        self._video_chip(has)
        want = bool(st.get("video")) and self.db.get("video") != "0"
        if want != self.video_shown:
            self.video_shown = want
            if self.pip_on and not want:
                self.toggle_pip()
            if not self.pip_on:
                self._dock_video(want)
        hot = want and not self.pip_on and (getattr(self.player, "hover", False) or self._tools_mouse)
        if hot != self._tools_hot:
            self._tools_hot = hot
            for b in self.tool_labels:
                b.configure(fg=self.TEXT if hot else self.PANEL)

    def _dock_video(self, show):
        if show:
            self.video_tools.pack(anchor="w", before=self.title_lbl)
            self.video_box.pack(anchor="w", pady=(0, 8), before=self.title_lbl)
        else:
            self.video_tools.pack_forget()
            self.video_box.pack_forget()

    def _raise_native(self, w):
        if os.name != "nt":
            return
        try:
            import ctypes
            hwnd = w.winfo_id()
            ctypes.windll.user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010 | 0x0040)  # HWND_TOP
        except Exception:
            pass

    def _fit_video_child(self):
        """Keep mpv's embedded window the size of our video area (Windows doesn't do this by itself)."""
        if os.name != "nt":
            return
        try:
            import ctypes
            u = ctypes.windll.user32
            child = u.GetWindow(self.video_surface.winfo_id(), 5)  # GW_CHILD
            if child:
                u.MoveWindow(child, 0, 0, self.video_surface.winfo_width(), self.video_surface.winfo_height(), True)
        except Exception:
            pass

    def toggle_video_size(self):
        self.video_big = not self.video_big
        if not self.pip_on:
            w, h = (480, 270) if self.video_big else (288, 162)
            self.video_box.configure(width=w, height=h)

    def _video_fullscreen(self):
        if self.pip_on:
            self.toggle_pip()
        self.player.toggle_fullscreen()

    def hide_video(self):
        """Stop showing (and decoding) video; audio keeps playing."""
        if self.db.get("video") != "0":
            self.toggle_video()

    def toggle_pip(self):
        """Pop the video out into a small always-on-top window (and dock it back)."""
        if not self.video_shown and not self.pip_on:
            if self.db.get("video") == "0":
                self.toggle_video()
            self.set_status("PiP shows when an episode has video")
            return
        tkc = self.root.tk.call
        if not self.pip_on:
            self.pip_on = True
            self._dock_video(False)
            tkc("wm", "manage", self.video_box)
            tkc("wm", "title", self.video_box, "PodLite video")
            tkc("wm", "attributes", self.video_box, "-topmost", 1)
            tkc("wm", "protocol", self.video_box, "WM_DELETE_WINDOW", self.root.register(self.toggle_pip))
            sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
            tkc("wm", "geometry", self.video_box, f"480x270+{sw - 520}+{sh - 360}")
            self.video_box.configure(width=480, height=270)
        else:
            self.pip_on = False
            tkc("wm", "forget", self.video_box)
            w, h = (480, 270) if self.video_big else (288, 162)
            self.video_box.configure(width=w, height=h)
            if self.video_shown:
                self._dock_video(True)
        self.root.after(150, self._fit_video_child)

    def pb_speed(self, d):
        s = self.pb.set_speed(float(self.db.get("speed") or 1) + d)
        self.speed_var.set(f"{s:.1f}×")

    # ================= navigation =================
    def reload_nav(self, keep=False):
        self.downloads.sync(self.pb.current["id"] if self.pb.current else None)
        cur = self.nav.selection()
        open_state = {k: self.nav.item(k, "open") for k in ("h:pl", "h:pod") if self.nav.exists(k)}
        self.nav.delete(*self.nav.get_children())
        n_up = len(self.db.playlist_episodes(UP_NEXT_ID))
        self.nav.insert("", "end", "pl:1", text=f"Up Next ({n_up})")
        self.nav.insert("", "end", "new", text="New episodes")
        self.nav.insert("", "end", "prog", text="In progress")
        self.nav.insert("", "end", "disc", text="Discover for you")
        self.nav.insert("", "end", "charts", text="Top charts")
        self.nav.insert("", "end", "radio", text="Radio")
        self.nav.insert("", "end", "h:pl", text="PLAYLISTS", open=open_state.get("h:pl", True), tags=("hdr",))
        for pl in self.db.playlists():
            if pl["id"] != UP_NEXT_ID:
                self.nav.insert("h:pl", "end", f"pl:{pl['id']}", text=f"{pl['name']} ({pl['n']})")
        self.nav.insert("h:pl", "end", "newpl", text="+ New playlist")
        pods = self.db.podcasts()
        self.nav.insert("", "end", "h:pod", text=f"FOLLOWING · {len(pods)}", open=open_state.get("h:pod", True),
                        tags=("hdr",))
        for p in pods:
            label = p["title"] or p["feed_url"]
            if p["unplayed"]:
                label += f"  ({p['unplayed']})"
            self.nav.insert("h:pod", "end", f"pod:{p['id']}", text=label)
        if keep and cur and self.nav.exists(cur[0]):
            self._suppress_nav = True
            self.nav.selection_set(cur[0])

    def select_nav(self, key):
        if self.nav.exists(key):
            self.nav.selection_set(key)
            self.nav.see(key)

    def _nav_changed(self):
        if getattr(self, "_suppress_nav", False):
            self._suppress_nav = False
            return
        sel = self.nav.selection()
        if not sel:
            return
        key = sel[0]
        if key.startswith("h:"):
            return
        if key == "newpl":
            name = simpledialog.askstring("New playlist", "Playlist name:", parent=self.root)
            if name and name.strip():
                plid = self.db.create_playlist(name.strip())
                self.reload_nav()
                self.select_nav(f"pl:{plid}")
            return
        self.view = key
        self.refresh_view()

    def _context(self):
        if self.view and self.view.startswith("pl:"):
            return int(self.view[3:])
        return None

    # ================= views =================
    def _toolbar(self, *widgets):
        for w in self.toolbar.winfo_children():
            w.destroy()
        for spec in widgets:
            spec(self.toolbar)

    def _btn(self, text, cmd):
        return lambda parent: ttk.Button(parent, text=text, command=cmd, style="Link.TButton").pack(side="left", padx=(6, 0))

    def _set_columns(self, kind):
        if kind == "ep":
            cols = ("podcast", "date", "len", "state")
            self.tree.configure(columns=cols, show="tree")
            self.tree.heading("#0", text="Episode")
            self.tree.column("#0", width=380, stretch=True)
            for c, t, w in (("podcast", "Podcast", 170), ("date", "Date", 80), ("len", "Length", 70),
                            ("state", "", 90)):
                self.tree.heading(c, text=t)
                self.tree.column(c, width=w, stretch=(c == "podcast"))
        else:
            cols = ("author", "genre", "info", "follow")
            self.tree.configure(columns=cols, show="tree")
            self.tree.heading("#0", text="Podcast")
            self.tree.column("#0", width=320, stretch=True)
            for c, t, w in (("author", "By", 170), ("genre", "Genre", 110), ("info", "", 150), ("follow", "", 44)):
                self.tree.heading(c, text=t)
                self.tree.column(c, width=w, stretch=(c == "author"), anchor="center" if c == "follow" else "w")

    def refresh_view(self, keep_selection=False):
        v = self.view
        if not v:
            return
        if not keep_selection:
            self._set_detail("")
        if v in ("disc", "charts", "search", "radio") and keep_selection:
            return  # directory views don't change with playback
        sel = self.tree.selection() if keep_selection else ()
        y = self.tree.yview()[0] if keep_selection else 0
        if v.startswith("pl:"):
            plid = int(v[3:])
            pl = self.db.playlist(plid)
            if not pl:
                self.view = None
                return
            self.title_var.set(pl["name"])
            tb = [self._btn("Play all", lambda: self.play_first(plid)),
                  self._btn("Remove", self.remove_selected),
                  self._btn("Move up", lambda: self.move_selected(-1)),
                  self._btn("Move down", lambda: self.move_selected(1)),
                  self._btn("Clear", lambda: self.clear_playlist(plid))]
            if not pl["builtin"]:
                tb += [self._btn("Rename", lambda: self.rename_playlist(plid)),
                       self._btn("Delete playlist", lambda: self.delete_playlist(plid))]
            self._toolbar(*tb)
            self._show_episodes(self.db.playlist_episodes(plid), show_podcast=True)
        elif v == "new":
            self.title_var.set("New episodes")
            self._toolbar(self._btn("Refresh feeds", lambda: self.refresh_feeds(False)),
                          self._btn("Add to Up Next", lambda: self.add_to(UP_NEXT_ID)),
                          self._btn("Mark played", self.toggle_played))
            self._show_episodes(self.db.new_episodes(), show_podcast=True)
        elif v == "prog":
            self.title_var.set("In progress")
            self._toolbar(self._btn("Mark played", self.toggle_played))
            self._show_episodes(self.db.in_progress(), show_podcast=True)
        elif v.startswith("pod:"):
            pid = int(v[4:])
            p = self.db.podcast(pid)
            if not p:
                self.view = None
                return
            self.title_var.set(p["title"] or p["feed_url"])
            self._toolbar(self._btn("Refresh", lambda: self.refresh_feeds(False, [pid])),
                          self._btn("Add to Up Next", lambda: self.add_to(UP_NEXT_ID)),
                          self._btn("Mark all played", lambda: self.mark_all_played(pid)),
                          self._btn("Similar shows", lambda: self.similar(pid)),
                          self._btn("Unfollow", lambda: self.unfollow(pid)))
            self._show_episodes(self.db.episodes_for(pid), show_podcast=False)
            if not keep_selection:
                self._set_detail(f"{p['title']}\n{p['author']}\n\n{p['description']}")
        elif v == "libsearch":
            self._show_episodes(self.db.search_library(self.search_var.get().strip()), show_podcast=True)
        elif v == "disc":
            self.show_discover()
        elif v == "charts":
            self.show_charts()
        elif v == "radio":
            self.show_radio()
        if keep_selection:
            ok = [s for s in sel if self.tree.exists(s)]
            if ok:
                self.tree.selection_set(ok)
            self.tree.yview_moveto(y)

    def _show_episodes(self, eps, show_podcast=True):
        self._set_columns("ep")
        self.tree.delete(*self.tree.get_children())
        self.rows = {}
        cur = self.pb.current["id"] if self.pb.current else None
        for e in eps:
            if e["id"] == cur:
                state, tags = "▶ now", ("now",)
            elif e["played"]:
                state, tags = "played", ("played",)
            elif e["position"] > 5 and e["duration"]:
                state, tags = f"{int(100 * e['position'] / e['duration'])}%", ()
            elif e["position"] > 5:
                state, tags = fmt_time(e["position"]), ()
            else:
                state, tags = "", ()
            if e["media"] == "video" and e["id"] != cur:
                state = ("▣ video  " + state).strip()
            if not e["played"] and e["id"] != cur and self.downloads.local(e["id"]):
                state = (state + "  saved").strip()
            iid = f"e{e['id']}"
            if self.tree.exists(iid):
                continue
            if len(self.rows) % 2:
                tags = tags + ("odd",)
            self.tree.insert("", "end", iid, text=e["title"], tags=tags,
                             values=(e["podcast_title"] if show_podcast else "", fmt_date(e["pub_ts"]),
                                     fmt_time(e["duration"]) if e["duration"] else "", state))
            self.rows[iid] = e
        if not eps:
            self._set_detail("Nothing here yet.")

    def _show_dir(self, results, info_key=None):
        self._set_columns("dir")
        self.tree.delete(*self.tree.get_children())
        self.rows = {}
        feeds_followed, _ = self.db.followed_keys()
        for i, r in enumerate(results):
            iid = f"d{i}"
            info = (r.get(info_key) or "") if info_key else (f"{r.get('episodes')} eps" if r.get("episodes") else "")
            mark = "✓" if r["feed_url"] in feeds_followed else "+"
            self.tree.insert("", "end", iid, text=f"{i + 1}.  {r['title']}", values=(r["author"], r["genre"], info, mark),
                             tags=(("following",) if mark == "✓" else ("follow",)) + (("odd",) if i % 2 else ()))
            self.rows[iid] = r

    def _update_follow_marks(self):
        feeds_followed, _ = self.db.followed_keys()
        for iid, r in self.rows.items():
            if iid.startswith("d") and self.tree.exists(iid):
                on = r["feed_url"] in feeds_followed
                self.tree.set(iid, "follow", "✓" if on else "+")
                odd = ("odd",) if "odd" in self.tree.item(iid, "tags") else ()
                self.tree.item(iid, tags=(("following",) if on else ("follow",)) + odd)

    def _tree_click(self, e):
        """Clicking the +/✓ cell follows or unfollows."""
        iid = self.tree.identify_row(e.y)
        if iid and iid.startswith("r") and self.tree.identify_column(e.x) == "#4" and iid in self.rows:
            self._toggle_fav(iid)
            return "break"
        if not iid or not iid.startswith("d") or self.tree.identify_column(e.x) != "#4":
            return None
        r = self.rows.get(iid)
        if not r:
            return None
        p = self.db.podcast_by_feed(r["feed_url"])
        if p:
            self.unfollow(p["id"])
        else:
            self.follow(r)
        return "break"

    def _set_detail(self, text):
        self.detail.configure(state="normal")
        self.detail.delete("1.0", "end")
        self.detail.insert("1.0", text)
        self.detail.configure(state="disabled")

    def show_detail(self):
        sel = self.tree.selection()
        if not sel or sel[0] not in self.rows:
            return
        r = self.rows[sel[0]]
        if sel[0].startswith("r"):
            self._set_detail(f"{r['name']}\n{r['tags']}\n{r['country']} · {r['codec']} {r['bitrate'] or ''}k\n"
                             f"{r['homepage']}\n\nDouble-click or Enter to play · click ☆ to favorite")
            return
        if sel[0].startswith("e"):
            ln = fmt_time(r["duration"]) if r["duration"] else "?"
            self._set_detail(f"{r['title']}\n{r['podcast_title']} · {fmt_date(r['pub_ts'])} · {ln}\n\n"
                             f"{r['description']}")
        else:
            self._set_detail(f"{r['title']}\nBy {r['author']} · {r['genre']} · {r.get('episodes') or '?'} episodes"
                             + (f"\nWhy: {r['why']}" if r.get("why") else "")
                             + "\n\nEnter or f = follow")

    # ================= directory: search / discover / charts =================
    def search_podcasts(self):
        term = self.search_var.get().strip()
        if not term:
            return
        if self.view == "radio":
            self.radio_tag = None
            self.show_radio(query=term)
            return
        if term.startswith("http://") or term.startswith("https://"):
            self.follow({"feed_url": term, "title": "", "author": "", "itunes_id": "", "genres": ""})
            return
        self.view = "search"
        self.nav.selection_remove(self.nav.selection())
        self.title_var.set(f"Podcasts matching “{term}”")
        self._toolbar()
        self.set_status("Searching…")
        self._show_dir([])

        def done(res):
            if self.view == "search":
                self.dir_results = res
                self._show_dir(res)
                self.set_status(f"{len(res)} results")
        cc = self.db.get("country")
        self.bg(lambda: directory.search(term, cc), done)

    def search_library(self):
        term = self.search_var.get().strip()
        if not term:
            return
        self.view = "libsearch"
        self.nav.selection_remove(self.nav.selection())
        self.title_var.set(f"My episodes matching “{term}”")
        self._toolbar(self._btn("Add to Up Next", lambda: self.add_to(UP_NEXT_ID)))
        self.refresh_view()

    def show_discover(self, force=False):
        self.title_var.set("Discover")
        self._toolbar(self._btn("Refresh suggestions", lambda: self.show_discover(force=True)))
        if self.suggest_cache is not None and not force:
            self._show_dir(self.suggest_cache, "why")
            return
        self._show_dir([])
        self.set_status("Finding suggestions…")
        rows = [dict(p) for p in self.db.podcasts()]
        feeds_f, ids_f = self.db.followed_keys()

        def done(res):
            self.suggest_cache = res[:300]
            if self.view == "disc":
                self._show_dir(self.suggest_cache, "why")
            self.set_status(f"{len(res)} suggestions")
        cc = self.db.get("country")
        self.bg(lambda: directory.suggestions(rows, cc, exclude_feeds=feeds_f, exclude_ids=ids_f), done)

    def show_charts(self, force=False):
        self.title_var.set("Top charts")
        names = [g[1] for g in charts.GENRES]
        cur = self.db.get("chart_genre") or "All podcasts"
        if cur not in names:
            cur = names[0]
        self.chart_var = tk.StringVar(value=cur)

        def combo(parent):
            cb = ttk.Combobox(parent, textvariable=self.chart_var, values=names, state="readonly", width=24)
            cb.pack(side="left", padx=(0, 6))
            cb.bind("<<ComboboxSelected>>", lambda e: (self.db.set("chart_genre", self.chart_var.get()),
                                                        self.show_charts()))
        self._toolbar(combo, self._btn("Update now", lambda: self.show_charts(force=True)))
        gid = dict((n, g) for g, n in charts.GENRES)[cur]
        country = self.db.get("country")
        res, ts = self.charts.cached(country, gid)
        if res is not None:
            self._show_dir(res, None)
            self.set_status("Chart from " + datetime.fromtimestamp(ts).strftime("%b %d %H:%M"))
        else:
            self._show_dir([])
        if res is None or force or self.charts.is_stale(country, gid):
            self.set_status("Updating chart…")

            def done(out):
                r, t = out
                if self.view == "charts" and self.chart_var.get() == cur:
                    self._show_dir(r, None)
                    self.set_status("Chart from " + datetime.fromtimestamp(t).strftime("%b %d %H:%M"))
            self.bg(lambda: self.charts.get(country, gid, force=True), done)

    # ================= radio =================
    radio_tag = "Popular"
    radio_results = None

    def show_radio(self, query=None):
        self.title_var.set("Radio")
        cur = self.radio_tag or "Popular"
        self.radio_var = tk.StringVar(value=cur if query is None else "Search")

        def combo(parent):
            cb = ttk.Combobox(parent, textvariable=self.radio_var, values=radio.TAGS, state="readonly", width=14)
            cb.pack(side="left", padx=(0, 6))
            cb.bind("<<ComboboxSelected>>", lambda e: self._radio_pick(self.radio_var.get()))
        self._toolbar(combo)
        if query is None and cur == "Favorites":
            self._show_stations(self.db.radio_favs())
            self.set_status(f"{len(self.db.radio_favs())} favorite stations")
            return
        if query is None and self.radio_results is not None and self.radio_results[0] == cur:
            self._show_stations(self.radio_results[1])
            return
        self._show_stations([])
        self.set_status("Loading stations…")

        def work():
            if query:
                return radio.search(query)
            return radio.top() if cur == "Popular" else radio.by_tag(cur)

        def done(res):
            self.radio_results = (query or cur, res)
            if self.view == "radio":
                self._show_stations(res)
                self.set_status(f"{len(res)} stations" + (f" for “{query}”" if query else ""))
        self.bg(work, done)

    def _radio_pick(self, tag):
        self.radio_tag = tag
        self.radio_results = None
        self.show_radio()

    def _show_stations(self, stations):
        self._set_columns("dir")
        self.tree.delete(*self.tree.get_children())
        self.rows = {}
        favs = self.db.radio_fav_ids()
        playing = self.pb.radio["uuid"] if self.pb.radio and not self.pb.current else None
        for i, st in enumerate(stations):
            iid = f"r{i}"
            q = " ".join(x for x in (st["codec"], f"{st['bitrate']}k" if st["bitrate"] else "") if x)
            self.tree.insert("", "end", iid, text=("▶  " if st["uuid"] == playing else "") + st["name"],
                             values=(st["tags"], st["country"], q, "★" if st["uuid"] in favs else "☆"),
                             tags=(("now",) if st["uuid"] == playing else ()) + (("odd",) if i % 2 else ()))
            self.rows[iid] = st
        if not stations:
            self._set_detail("Pick a genre, or type in the search box and press Enter to find stations.")

    def _toggle_fav(self, iid):
        st = self.rows[iid]
        if st["uuid"] in self.db.radio_fav_ids():
            self.db.remove_radio_fav(st["uuid"])
            self.tree.set(iid, "follow", "☆")
            if self.radio_tag == "Favorites":
                self.show_radio()
        else:
            self.db.add_radio_fav(st)
            self.tree.set(iid, "follow", "★")
            self.set_status(f"Saved {st['name']}")

    def play_station(self, st):
        if isinstance(self.player, NullPlayer):
            messagebox.showwarning("No audio player", "mpv was not found. Set its path in Settings.")
            return
        self.pb.play_station(st)
        radio.count_click(st["uuid"])
        self.now_title.set(st["name"])
        self.now_sub.set("Radio" + (f" · {st['tags']}" if st["tags"] else ""))
        if self.view == "radio":
            sel = self.tree.selection()
            self._show_stations([self.rows[k] for k in sorted(self.rows, key=lambda k: int(k[1:]))])
            if sel and self.tree.exists(sel[0]):
                self.tree.selection_set(sel[0])
        self.set_status("")

    def _chart_daily(self):
        """Keep every genre chart at most a day old, one request at a time in the background."""
        country = self.db.get("country")
        stale = [g for g, _ in charts.GENRES if self.charts.is_stale(country, g)]

        def work():
            n = 0
            for g in stale:
                try:
                    self.charts.fetch(country, g)
                    n += 1
                except Exception as e:
                    self.log.info("chart %s update failed: %r", g or "all", e)
                time.sleep(1.5)
            return n
        if stale:
            self.bg(work, lambda n: self.log.info("daily charts: updated %d of %d", n, len(stale)))
        self.root.after(CHART_CHECK_MS, self._chart_daily)

    def similar(self, pid):
        p = self.db.podcast(pid)
        if not p:
            return
        self.view = "search"
        self.nav.selection_remove(self.nav.selection())
        self.title_var.set(f"Shows similar to {p['title']}")
        self._toolbar()
        self._show_dir([])
        feeds_f, ids_f = self.db.followed_keys()
        rows = [dict(p)]
        cc = self.db.get("country")

        def work():
            if not rows[0]["genres"] and rows[0]["itunes_id"]:
                found = directory.lookup([rows[0]["itunes_id"]], cc)
                if found:
                    rows[0]["genres"] = found[0]["genres"]
            if not rows[0]["genres"]:
                return directory.search(rows[0]["author"] or rows[0]["title"], cc)
            return directory.suggestions(rows, cc, exclude_feeds=feeds_f, exclude_ids=ids_f)

        def done(res):
            if self.view == "search":
                self._show_dir(res, "why")
        self.bg(work, done)

    # ================= following & feeds =================
    def follow_selected(self):
        for iid in self.tree.selection():
            if iid.startswith("d") and iid in self.rows:
                self.follow(self.rows[iid])

    def follow(self, r):
        if self.db.podcast_by_feed(r["feed_url"]):
            self.set_status("Already following")
            return
        pid = self.db.add_podcast(r["feed_url"], r.get("title", ""), r.get("author", ""),
                                  r.get("itunes_id", ""), r.get("genres", ""))
        self.log.info("follow %s %s", r.get("title"), r["feed_url"])
        self.set_status(f"Following {r.get('title') or 'feed'}")
        self.reload_nav(keep=True)
        if self.view in ("search", "disc", "charts"):
            self._update_follow_marks()
        self.refresh_feeds(False, [pid])

    def add_feed_url(self):
        url = simpledialog.askstring("Add feed", "RSS feed URL:", parent=self.root)
        if url and url.strip().startswith("http"):
            self.follow({"feed_url": url.strip()})

    def unfollow(self, pid):
        p = self.db.podcast(pid)
        if p and messagebox.askyesno("Unfollow", f"Unfollow “{p['title']}”? Its episodes are removed from "
                                                 "playlists too."):
            if self.pb.current and self.pb.current["podcast_id"] == pid:
                self.pb.stop()
                self.pb.current = None
            self.db.remove_podcast(pid)
            if self.view in ("search", "disc", "charts"):
                self.reload_nav(keep=True)
                self._update_follow_marks()
            else:
                self.reload_nav()
                self.select_nav("new")

    def mark_all_played(self, pid):
        self.db.mark_all_played(pid)
        self.refresh_view(True)
        self.reload_nav(keep=True)

    def refresh_feeds(self, stale_only=False, pids=None, open_after=False):
        pods = [self.db.podcast(i) for i in pids] if pids else self.db.podcasts()
        now = time.time()
        todo = [dict(p) for p in pods if p and (not stale_only or now - p["last_refresh"] > FEED_MAX_AGE)]
        if not todo:
            return
        self.refreshing += len(todo)
        self.set_status(f"Refreshing {self.refreshing} feed(s)…")
        max_eps = int(self.db.get("episodes_per_feed") or 300)
        for p in todo:
            def work(p=p):
                return feeds.download_feed(p["feed_url"], p["etag"], p["last_modified"])

            def done(res, p=p):
                self.refreshing -= 1
                if res is None:
                    self.db.touch_refresh(p["id"])
                elif self.db.podcast(p["id"]):
                    feed, et, lm = res
                    n = self.db.store_feed(p["id"], feed, et, lm, max_eps)
                    if n:
                        self.log.info("feed %s: %d new", p["feed_url"], n)
                self._refresh_progress(open_after and p["id"])

            def fail(e, p=p):
                self.refreshing -= 1
                self.log.warning("feed failed %s: %r", p["feed_url"], e)
                self.set_status(f"Feed failed: {(p['title'] or p['feed_url'])[:30]}")
                self._refresh_progress(None)
            self.bg(work, done, fail)

    def _refresh_progress(self, open_pid):
        if self.refreshing <= 0:
            self.refreshing = 0
            self.set_status("Feeds up to date")
        else:
            self.set_status(f"Refreshing {self.refreshing} feed(s)…")
        self.reload_nav(keep=not open_pid)
        if open_pid:
            self.select_nav(f"pod:{open_pid}")
        elif self.view and (self.view in ("new", "prog") or self.view.startswith(("pod:", "pl:"))):
            self.refresh_view(keep_selection=True)

    def _night_tick(self):
        if schedule.apply(self.db):
            on = self.db.get("night_owl") == "1"
            self.log.info("Night Owl schedule: turned %s", "on" if on else "off")
            self._rebuild()
            self.set_status("Night Owl mode on (scheduled)" if on else "Night Owl mode off (scheduled)")
        self.root.after(30_000, self._night_tick)

    def _on_saved(self, eid):
        if self.view and self.tree.exists(f"e{eid}"):
            self.refresh_view(keep_selection=True)

    def _periodic_refresh(self):
        self.refresh_feeds(stale_only=True)
        self.root.after(PERIODIC_REFRESH_MS, self._periodic_refresh)

    # ================= list actions =================
    def _sel_episodes(self):
        return [self.rows[i]["id"] for i in self.tree.selection() if i.startswith("e") and i in self.rows]

    def activate(self):
        sel = self.tree.selection()
        if not sel:
            return
        if sel[0].startswith("r"):
            self.play_station(self.rows[sel[0]])
        elif sel[0].startswith("d"):
            self.follow_selected()
        else:
            eps = self._sel_episodes()
            if eps:
                self.play(eps[0], self._context())

    def play_first(self, plid):
        nxt = self.db.next_in_playlist(plid, None)
        if nxt:
            self.play(nxt, plid if plid != UP_NEXT_ID else None)

    def add_to(self, plid, front=False):
        eps = self._sel_episodes()
        if not eps:
            return
        self.db.add_to_playlist(plid, eps, front=front)
        name = self.db.playlist(plid)["name"]
        self.set_status(f"Added {len(eps)} to {name}")
        self.reload_nav(keep=True)
        if self.view == f"pl:{plid}":
            self.refresh_view(True)

    def remove_selected(self):
        plid = self._context()
        if plid is None and self.view != "pl:1":
            return
        plid = plid or UP_NEXT_ID
        self.db.remove_from_playlist(plid, self._sel_episodes())
        self.refresh_view(True)
        self.reload_nav(keep=True)

    def move_selected(self, delta):
        plid = self._context()
        eps = self._sel_episodes()
        if plid is None or len(eps) != 1:
            return
        self.db.move_in_playlist(plid, eps[0], delta)
        self.refresh_view()
        iid = f"e{eps[0]}"
        if self.tree.exists(iid):
            self.tree.selection_set(iid)
            self.tree.focus(iid)
            self.tree.see(iid)

    def toggle_played(self):
        for eid in self._sel_episodes():
            ep = self.db.episode(eid)
            self.db.set_played(eid, not ep["played"])
        self.refresh_view(True)
        self.reload_nav(keep=True)

    def clear_playlist(self, plid):
        if messagebox.askyesno("Clear", "Remove every episode from this playlist?"):
            self.db.clear_playlist(plid)
            self.refresh_view()
            self.reload_nav(keep=True)

    def rename_playlist(self, plid):
        name = simpledialog.askstring("Rename", "New name:", parent=self.root,
                                      initialvalue=self.db.playlist(plid)["name"])
        if name and name.strip():
            self.db.rename_playlist(plid, name.strip())
            self.reload_nav(keep=True)
            self.refresh_view()

    def delete_playlist(self, plid):
        if messagebox.askyesno("Delete playlist", "Delete this playlist? (Episodes stay in your library.)"):
            self.db.delete_playlist(plid)
            self.reload_nav()
            self.select_nav("pl:1")

    def _playlist_menu(self):
        m = tk.Menu(self.root, tearoff=False)
        for pl in self.db.playlists():
            m.add_command(label=f"Add to {pl['name']}", command=lambda i=pl["id"]: self.add_to(i))

        def new_and_add():
            name = simpledialog.askstring("New playlist", "Playlist name:", parent=self.root)
            if name and name.strip():
                self.add_to(self.db.create_playlist(name.strip()))
        m.add_command(label="Add to new playlist…", command=new_and_add)
        return m

    def _playlist_menu_at_selection(self):
        sel = self.tree.selection()
        if not sel:
            return
        bbox = self.tree.bbox(sel[0]) or (0, 0, 0, 0)
        self._playlist_menu().tk_popup(self.tree.winfo_rootx() + 40, self.tree.winfo_rooty() + bbox[1] + 20)

    def _list_menu(self, e):
        iid = self.tree.identify_row(e.y)
        if not iid:
            return
        if iid not in self.tree.selection():
            self.tree.selection_set(iid)
        m = tk.Menu(self.root, tearoff=False)
        if iid.startswith("r"):
            st = self.rows[iid]
            m.add_command(label="Play", command=lambda: self.play_station(st))
            fav = st["uuid"] in self.db.radio_fav_ids()
            m.add_command(label="Remove from favorites" if fav else "Add to favorites",
                          command=lambda: self._toggle_fav(iid))
            if st["homepage"]:
                m.add_command(label="Open station website", command=lambda: self._open(st["homepage"]))
            m.tk_popup(e.x_root, e.y_root)
            return
        if iid.startswith("d"):
            m.add_command(label="Follow", command=self.follow_selected)
        else:
            m.add_command(label="Play", command=self.activate)
            m.add_command(label="Play next (front of Up Next)", command=lambda: self.add_to(UP_NEXT_ID, True))
            m.add_command(label="Add to Up Next", command=lambda: self.add_to(UP_NEXT_ID))
            m.add_cascade(label="Add to playlist", menu=self._playlist_menu())
            m.add_command(label="Mark played / unplayed", command=self.toggle_played)
            if self._context() is not None or self.view == "pl:1":
                m.add_separator()
                m.add_command(label="Remove from this playlist", command=self.remove_selected)
            r = self.rows.get(iid)
            if r and r["link"]:
                m.add_command(label="Open episode web page", command=lambda: self._open(r["link"]))
        m.tk_popup(e.x_root, e.y_root)

    def _nav_menu(self, e):
        iid = self.nav.identify_row(e.y)
        if not iid:
            return
        m = tk.Menu(self.root, tearoff=False)
        if iid.startswith("pod:"):
            pid = int(iid[4:])
            m.add_command(label="Refresh", command=lambda: self.refresh_feeds(False, [pid]))
            m.add_command(label="Mark all played", command=lambda: self.mark_all_played(pid))
            m.add_command(label="Similar shows", command=lambda: self.similar(pid))
            m.add_separator()
            m.add_command(label="Unfollow", command=lambda: self.unfollow(pid))
        elif iid.startswith("pl:") and iid != "pl:1":
            plid = int(iid[3:])
            m.add_command(label="Rename", command=lambda: self.rename_playlist(plid))
            m.add_command(label="Delete", command=lambda: self.delete_playlist(plid))
        else:
            return
        m.tk_popup(e.x_root, e.y_root)

    # ================= files / settings / diagnostics =================
    def _open(self, path):
        try:
            if os.name == "nt":
                os.startfile(path)  # noqa
            elif sys.platform == "darwin":
                subprocess.Popen(["open", path])
            else:
                subprocess.Popen(["xdg-open", path])
        except Exception as e:
            messagebox.showerror("Open", str(e))

    def import_opml(self):
        path = filedialog.askopenfilename(filetypes=[("OPML", "*.opml *.xml"), ("All files", "*.*")])
        if not path:
            return
        try:
            items = opml.read_opml(path)
        except Exception as e:
            messagebox.showerror("Import OPML", str(e))
            return
        new = []
        for it in items:
            if not self.db.podcast_by_feed(it["feed_url"]):
                new.append(self.db.add_podcast(it["feed_url"], it["title"]))
        self.reload_nav()
        self.set_status(f"Imported {len(new)} podcasts")
        self.refresh_feeds(False, new)

    def export_backup(self):
        path = filedialog.asksaveasfilename(defaultextension=".json", initialfile="podlite-backup.json",
                                            filetypes=[("PodLite backup", "*.json")])
        if not path:
            return
        self.pb.save_position()
        try:
            n = backup.export_backup(self.db, path)
            messagebox.showinfo("Backup saved", f"Saved {n['podcasts']} shows, {n['episodes']} episode states, "
                                f"{n['playlists']} playlists and {n['radio']} radio favorites.\n\n"
                                "Import this file in PodLite on your phone or another PC.")
        except Exception as e:
            messagebox.showerror("Export failed", str(e))

    def import_backup(self):
        path = filedialog.askopenfilename(filetypes=[("PodLite backup", "*.json"), ("All files", "*.*")])
        if not path:
            return
        try:
            n = backup.import_backup(self.db, path)
        except Exception as e:
            messagebox.showerror("Import failed", str(e))
            return
        self.log.info("imported backup %s: %s", path, n)
        self.suggest_cache = None
        self.player.set_volume(float(self.db.get("volume") or 100))
        self._rebuild()   # picks up accent / Night Owl / visualizer settings
        self.refresh_feeds(False, n["new_podcasts"])
        messagebox.showinfo("Backup imported", f"Added {len(n['new_podcasts'])} new shows, restored "
                            f"{n['episodes']} episode states, {n['playlists']} playlists and {n['radio']} radio favorites.")

    def export_opml(self):
        path = filedialog.asksaveasfilename(defaultextension=".opml", initialfile="podlite-subscriptions.opml")
        if path:
            opml.write_opml(path, self.db.podcasts())
            self.set_status("Exported subscriptions")

    def bug_report(self):
        """Shows a plain-text summary of the recent logs with Copy (paste it to Claude) and Save zip."""
        self.log.info("bug report opened")
        for h in self.log.handlers:
            h.flush()
        mpv = getattr(self.player, "exe", "") or find_mpv(self.db.get("mpv_path"))
        try:
            text = bug_summary(self.data_dir, self.db, mpv)
        except Exception as e:
            self.log.exception("bug summary failed")
            text = f"Could not summarize the logs: {e!r}\nUse Save zip instead."
        w = tk.Toplevel(self.root)
        w.title("Bug report")
        w.transient(self.root)
        f = ttk.Frame(w, padding=10)
        f.pack(fill="both", expand=True)
        ttk.Label(f, text="What happened? (optional, e.g. stopped around 2am)").pack(anchor="w")
        note = tk.StringVar()
        ttk.Entry(f, textvariable=note, width=90).pack(fill="x", pady=(2, 8))
        box = ttk.Frame(f)
        box.pack(fill="both", expand=True)
        t = tk.Text(box, width=110, height=30, wrap="none", font=("Consolas", 9))
        sy = ttk.Scrollbar(box, orient="vertical", command=t.yview)
        t.configure(yscrollcommand=sy.set)
        sy.pack(side="right", fill="y")
        t.pack(side="left", fill="both", expand=True)
        t.insert("1.0", text)
        t.configure(state="disabled")

        def full():
            n = note.get().strip()
            return n, (text.replace("What happened (user): (not given)", "What happened (user): " + n, 1) if n else text)

        def copy():
            n, s = full()
            self.log.info("bug report copied: %s", n)
            self.root.clipboard_clear()
            self.root.clipboard_append(s)
            self.root.update()  # keep the clipboard after the window closes
            btn.configure(text="Copied ✓")
            self.set_status("Bug report copied. Paste it into your chat with Claude.")

        def save_zip():
            n, s = full()
            desk = os.path.join(os.path.expanduser("~"), "Desktop")
            path = filedialog.asksaveasfilename(
                parent=w, defaultextension=".zip", initialdir=desk if os.path.isdir(desk) else self.data_dir,
                initialfile=time.strftime("PodLite-bug-report-%Y%m%d-%H%M.zip"))
            if not path:
                return
            self.log.info("bug report saved: %s", n)
            for h in self.log.handlers:
                h.flush()
            try:
                make_bug_report(self.data_dir, self.db, path, mpv, n, summary=s)
                messagebox.showinfo("Bug report saved", f"Saved:\n{path}", parent=w)
            except Exception as e:
                messagebox.showerror("Bug report", str(e), parent=w)

        row = ttk.Frame(f)
        row.pack(fill="x", pady=(8, 0))
        btn = ttk.Button(row, text="Copy", command=copy)
        btn.pack(side="left")
        ttk.Button(row, text="Save zip…", command=save_zip).pack(side="left", padx=6)
        ttk.Button(row, text="Close", command=w.destroy).pack(side="right")

    def open_logs(self):
        self._open(os.path.join(self.data_dir, "logs"))

    def settings(self):
        w = tk.Toplevel(self.root)
        w.title("Settings")
        w.transient(self.root)
        w.resizable(False, False)
        f = ttk.Frame(w, padding=10)
        f.pack()
        fields = [("mpv_path", "mpv.exe path (blank = auto)"), ("country", "Store country code (us, gb, ca…)"),
                  ("skip_back", "Skip back seconds"), ("skip_forward", "Skip forward seconds"),
                  ("episodes_per_feed", "Max episodes kept per feed"),
                  ("download_ahead", "Save for offline: next N in Up Next (0 = off)"),
                  ("night_owl_from", "Night Owl schedule starts (HH:MM)"),
                  ("night_owl_to", "Night Owl schedule ends (HH:MM)")]
        vars_ = {}
        for i, (k, label) in enumerate(fields):
            ttk.Label(f, text=label).grid(row=i, column=0, sticky="w", pady=2)
            v = tk.StringVar(value=self.db.get(k))
            ttk.Entry(f, textvariable=v, width=40).grid(row=i, column=1, pady=2)
            vars_[k] = v
        ttk.Button(f, text="Browse…", command=lambda: vars_["mpv_path"].set(
            filedialog.askopenfilename(parent=w, filetypes=[("mpv", "mpv*"), ("All", "*.*")]) or
            vars_["mpv_path"].get())).grid(row=0, column=2, padx=4)
        checks = [("autoplay", "Auto-play next episode when one ends"),
                  ("remove_played_from_up_next", "Remove finished episodes from Up Next"),
                  ("night_owl_auto", "Turn Night Owl mode on and off on that schedule")]
        cvars = {}
        for j, (k, label) in enumerate(checks, len(fields)):
            v = tk.BooleanVar(value=self.db.get(k) == "1")
            ttk.Checkbutton(f, text=label, variable=v).grid(row=j, column=0, columnspan=2, sticky="w")
            cvars[k] = v

        def save():
            for k in ("night_owl_from", "night_owl_to"):
                m = schedule.parse_hhmm(vars_[k].get())
                if m is None:
                    messagebox.showwarning("Settings", "Night Owl times look like 22:00 or 7:30.", parent=w)
                    return
                vars_[k].set("%d:%02d" % divmod(m, 60))
            if not vars_["download_ahead"].get().strip().isdigit():
                vars_["download_ahead"].set("0")
            old_mpv = self.db.get("mpv_path")
            old_sched = [self.db.get(k) for k in ("night_owl_auto", "night_owl_from", "night_owl_to")]
            for k, v in vars_.items():
                self.db.set(k, v.get().strip())
            for k, v in cvars.items():
                self.db.set(k, "1" if v.get() else "0")
            self.suggest_cache = None
            w.destroy()
            self.downloads.sync(self.pb.current["id"] if self.pb.current else None)
            if [self.db.get(k) for k in ("night_owl_auto", "night_owl_from", "night_owl_to")] != old_sched:
                self.db.set("night_owl_sched_state", "")   # apply the new schedule right away
                if schedule.apply(self.db):
                    self._rebuild()
            if self.db.get("mpv_path") != old_mpv or isinstance(self.player, NullPlayer):
                try:
                    self.player.shutdown()
                except Exception:
                    pass
                self.start_player()
        ttk.Button(f, text="Save", command=save).grid(row=20, column=1, sticky="e", pady=(8, 0))

    def check_update(self, manual=False):
        self.db.set("last_update_check", time.time())
        if manual:
            self.set_status("Checking for updates…")

        def done(upd):
            if not upd:
                if manual:
                    self.set_status(f"Up to date (build {updater.BUILD})")
                return
            if not updater.can_self_update():
                if messagebox.askyesno("Update available",
                                       f"Build {upd['build']} is available. Open the download page?"):
                    self._open(upd["page"])
                return
            if messagebox.askyesno("Update available",
                                   f"Build {upd['build']} is available (you have {updater.BUILD}).\n"
                                   "Download and restart now? Your library and positions are kept."):
                self.set_status("Downloading update…")
                self.bg(lambda: updater.download_and_stage(upd), lambda staged: self._apply_update(staged, upd["build"]),
                        lambda e: messagebox.showerror("Update failed", str(e)))

        def fail(e):
            self.log.info("update check failed: %r", e)
            if manual:
                self.set_status("Update check failed")
        self.bg(updater.check, done, fail)

    def _apply_update(self, staged, build):
        self.log.info("applying update to build %s from %s", build, staged)
        self.db.set("updating_to", build)
        try:
            updater.launch_swap_and_restart(staged, self.data_dir)
        except Exception as e:
            self.log.error("could not start updater: %r", e)
            messagebox.showerror("Update failed", str(e))
            return
        self.quit()

    def quit(self):
        try:
            self.pb.save_position()
            self.db.set("geometry", self.root.geometry())
            self.keepawake.set(False)
            self.player.shutdown()
            self.log.info("exit")
        finally:
            self.pool.shutdown(wait=False, cancel_futures=True)
            self.db.close()
            for h in self.log.handlers:
                h.flush()
            self.root.destroy()
            # Background downloads (feeds, charts) must not keep an invisible process alive —
            # that also blocked the updater, which waits for this process to exit.
            os._exit(0)


def main():
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
