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

from .core import charts, directory, feeds, opml, updater
from .core.db import DB, UP_NEXT_ID, default_data_dir
from .core.diagnostics import VERSION, KeepAwake, make_bug_report, setup_logging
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


class NullPlayer:
    """Stands in when mpv is missing so browsing still works."""
    status = {}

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
        self.pb = Playback(self.db, self.player, self.log)

        root.title("PodLite")
        root.geometry(self.db.get("geometry") or "1000x640")
        root.minsize(700, 420)
        self._build()
        self._bind_keys()
        self.start_player()
        self.reload_nav()
        self.select_nav("new")
        root.after(50, self._pump)
        root.after(800, lambda: self.refresh_feeds(stale_only=True))
        root.after(PERIODIC_REFRESH_MS, self._periodic_refresh)
        root.after(5000, self._chart_daily)
        if time.time() - float(self.db.get("last_update_check") or 0) > 12 * 3600:
            root.after(4000, lambda: self.check_update(manual=False))
        root.protocol("WM_DELETE_WINDOW", self.quit)

    # ================= UI construction =================
    def _build(self):
        self._theme()

        menubar = tk.Menu(self.root)
        m = tk.Menu(menubar, tearoff=False)
        m.add_command(label="Refresh all feeds  (F5)", command=lambda: self.refresh_feeds(False))
        m.add_command(label="Add feed by URL…", command=self.add_feed_url)
        m.add_separator()
        m.add_command(label="Import OPML…", command=self.import_opml)
        m.add_command(label="Export OPML…", command=self.export_opml)
        m.add_separator()
        m.add_command(label="Save bug report…", command=self.bug_report)
        m.add_command(label="Open log folder", command=self.open_logs)
        m.add_separator()
        m.add_command(label="Settings…", command=self.settings)
        m.add_command(label="Quit", command=self.quit)
        menubar.add_cascade(label="File", menu=m)
        h = tk.Menu(menubar, tearoff=False)
        h.add_command(label="Check for updates", command=lambda: self.check_update(manual=True))
        h.add_command(label="Keyboard shortcuts", command=self.show_keys)
        h.add_command(label="About", command=lambda: messagebox.showinfo(
            "PodLite", f"PodLite {VERSION} (build {updater.BUILD})\nLightweight podcast player.\nData: {self.data_dir}"))
        menubar.add_cascade(label="Help", menu=h)
        self.root.config(menu=menubar)

        top = ttk.Frame(self.root, padding=(10, 10, 10, 6))
        top.pack(fill="x")
        self.search_var = tk.StringVar()
        self.search_entry = ttk.Entry(top, textvariable=self.search_var)
        self.search_entry.pack(side="left", fill="x", expand=True)
        self.search_entry.bind("<Return>", lambda e: self.search_podcasts())
        self.search_entry.bind("<Control-Return>", lambda e: self.search_library())
        ttk.Button(top, text="Find podcasts", command=self.search_podcasts).pack(side="left", padx=(4, 0))
        ttk.Button(top, text="Search my episodes", command=self.search_library).pack(side="left", padx=(4, 0))
        self.status_var = tk.StringVar(value="")
        ttk.Label(top, textvariable=self.status_var, width=28, anchor="e", style="Sub.TLabel").pack(side="left", padx=(8, 0))

        pw = ttk.PanedWindow(self.root, orient="horizontal")
        pw.pack(fill="both", expand=True, padx=6, pady=2)

        navf = ttk.Frame(pw)
        self.nav = ttk.Treeview(navf, show="tree", selectmode="browse", style="Nav.Treeview")
        self.nav.column("#0", width=230)
        sb = ttk.Scrollbar(navf, command=self.nav.yview)
        self.nav.configure(yscrollcommand=sb.set)
        self.nav.pack(side="left", fill="both", expand=True)
        sb.pack(side="left", fill="y")
        self.nav.tag_configure("hdr", foreground=self.SUB, font=self.f_small)
        self.nav.bind("<<TreeviewSelect>>", lambda e: self._nav_changed())
        self.nav.bind("<Button-3>", self._nav_menu)
        pw.add(navf, weight=1)

        right = ttk.Frame(pw)
        self.toolbar = ttk.Frame(right)
        self.toolbar.pack(fill="x", pady=(0, 2))
        self.title_var = tk.StringVar()
        ttk.Label(right, textvariable=self.title_var, style="Title.TLabel", font=self.f_title).pack(anchor="w", pady=(2, 4))
        lf = ttk.Frame(right)
        lf.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(lf, selectmode="extended")
        sb2 = ttk.Scrollbar(lf, command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb2.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb2.pack(side="left", fill="y")
        self.tree.tag_configure("played", foreground="#6a6a6a")
        self.tree.tag_configure("now", foreground=self.ACCENT, font=self.f_bold)
        self.tree.tag_configure("following", foreground=self.SUB)
        self.tree.bind("<Button-1>", self._tree_click)
        self.tree.bind("<Double-1>", lambda e: None if self.tree.identify_column(e.x) == "#4" else self.activate())
        self.tree.bind("<Return>", lambda e: self.activate())
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.show_detail())
        self.tree.bind("<Button-3>", self._list_menu)
        self.detail = tk.Text(right, height=7, wrap="word", relief="flat",
                              background=self.PANEL, foreground=self.TEXT, insertbackground=self.TEXT,
                              borderwidth=0, highlightthickness=0, font=self.f_norm, padx=12, pady=8)
        self.detail.pack(fill="x", pady=(4, 0))
        self.detail.configure(state="disabled")
        pw.add(right, weight=4)

        # ----- player bar -----
        bar = ttk.Frame(self.root, padding=(12, 8, 12, 10), style="Bar.TFrame")
        bar.pack(side="bottom", fill="x", before=pw)
        self.now_var = tk.StringVar(value="Nothing playing")
        ttk.Label(bar, textvariable=self.now_var, anchor="w", style="Bar.TLabel", font=self.f_bold).pack(fill="x")
        prog = ttk.Frame(bar, style="Bar.TFrame")
        prog.pack(fill="x", pady=(4, 4))
        self.pos_var = tk.StringVar(value="0:00")
        ttk.Label(prog, textvariable=self.pos_var, width=8, anchor="w", style="BarSub.TLabel").pack(side="left")
        self.scale = ttk.Scale(prog, from_=0, to=1, orient="horizontal")
        self.scale.pack(side="left", fill="x", expand=True, padx=4)
        self.scale.bind("<ButtonPress-1>", lambda e: setattr(self, "dragging", True))
        self.scale.bind("<ButtonRelease-1>", self._seek_release)
        self.dur_var = tk.StringVar(value="0:00")
        ttk.Label(prog, textvariable=self.dur_var, width=8, anchor="e", style="BarSub.TLabel").pack(side="left")
        row = ttk.Frame(bar, style="Bar.TFrame")
        row.pack(fill="x")
        mid = ttk.Frame(row, style="Bar.TFrame")
        mid.pack(side="left", expand=True)
        ttk.Button(mid, text=f"−{self.db.get('skip_back')}s", style="Bar.TButton", command=self.pb_back).pack(side="left")
        self.play_btn = ttk.Button(mid, text="Play", width=8, style="Play.TButton", command=self.pb_toggle)
        self.play_btn.pack(side="left", padx=8)
        ttk.Button(mid, text=f"+{self.db.get('skip_forward')}s", style="Bar.TButton", command=self.pb_fwd).pack(side="left")
        ttk.Button(mid, text="Next ›", style="Bar.TButton", command=self.pb_next).pack(side="left", padx=(8, 0))
        right_c = ttk.Frame(row, style="Bar.TFrame")
        right_c.pack(side="right")
        self.video_btn = ttk.Button(right_c, style="Bar.TButton", command=self.toggle_video,
                                    text="Video: on" if self.db.get("video") != "0" else "Video: off")
        self.video_btn.pack(side="left")
        self.pip_on = False
        ttk.Button(right_c, text="PiP", style="Bar.TButton", command=self.toggle_pip).pack(side="left", padx=(0, 10))
        ttk.Button(right_c, text="−", width=2, style="Bar.TButton", command=lambda: self.pb_speed(-0.1)).pack(side="left")
        self.speed_var = tk.StringVar(value=f"{float(self.db.get('speed')):.1f}x")
        ttk.Label(right_c, textvariable=self.speed_var, width=5, anchor="center", style="Bar.TLabel").pack(side="left")
        ttk.Button(right_c, text="+", width=2, style="Bar.TButton", command=lambda: self.pb_speed(0.1)).pack(side="left")
        ttk.Label(right_c, text="   Vol", style="BarSub.TLabel").pack(side="left")
        self.vol = ttk.Scale(right_c, from_=0, to=130, orient="horizontal", length=90,
                             command=lambda v: self.player.set_volume(float(v)))
        self.vol.set(float(self.db.get("volume") or 100))
        self.vol.bind("<ButtonRelease-1>", lambda e: self.db.set("volume", int(self.vol.get())))
        self.vol.pack(side="left", padx=(4, 0))

    # ---------- look ----------
    BG, PANEL, FIELD, TEXT, SUB, ACCENT, SEL, LINE = (
        "#121212", "#1b1b1b", "#232323", "#e6e6e6", "#8c8c8c", "#e8743b", "#3a2a22", "#262626")

    def _theme(self):
        family = "Segoe UI" if os.name == "nt" else "DejaVu Sans"
        self.f_norm = (family, 10)
        self.f_bold = (family, 10, "bold")
        self.f_title = (family, 12, "bold")
        self.f_small = (family, 9)
        r = self.root
        r.configure(background=self.BG)
        r.option_add("*Font", self.f_norm)
        for k, v in (("*Menu.background", self.PANEL), ("*Menu.foreground", self.TEXT),
                     ("*Menu.activeBackground", self.ACCENT), ("*Menu.activeForeground", "#ffffff"),
                     ("*Menu.relief", "flat"), ("*TCombobox*Listbox.background", self.FIELD),
                     ("*TCombobox*Listbox.foreground", self.TEXT),
                     ("*TCombobox*Listbox.selectBackground", self.ACCENT)):
            r.option_add(k, v)
        st = ttk.Style()
        st.theme_use("clam")
        B, P, F, T, S, A = self.BG, self.PANEL, self.FIELD, self.TEXT, self.SUB, self.ACCENT
        st.configure(".", background=B, foreground=T, fieldbackground=F, bordercolor=self.LINE,
                     lightcolor=B, darkcolor=B, troughcolor=F, focuscolor=A, font=self.f_norm,
                     insertcolor=T, selectbackground=A, selectforeground="#ffffff")
        st.configure("TFrame", background=B)
        st.configure("Bar.TFrame", background=P)
        st.configure("TLabel", background=B, foreground=T)
        st.configure("Sub.TLabel", background=B, foreground=S, font=self.f_small)
        st.configure("Title.TLabel", background=B, foreground=T, font=self.f_title)
        st.configure("Bar.TLabel", background=P, foreground=T)
        st.configure("BarSub.TLabel", background=P, foreground=S, font=self.f_small)
        st.configure("TButton", background=F, foreground=T, borderwidth=0, padding=(10, 5), relief="flat")
        st.map("TButton", background=[("pressed", A), ("active", "#2e2e2e")])
        st.configure("Bar.TButton", background=P, foreground=T, borderwidth=0, padding=(8, 4))
        st.map("Bar.TButton", background=[("pressed", A), ("active", "#2a2a2a")])
        st.configure("Play.TButton", background=A, foreground="#ffffff", borderwidth=0, padding=(12, 4),
                     font=self.f_bold)
        st.map("Play.TButton", background=[("active", "#f08a55"), ("pressed", "#c95f2c")])
        st.configure("TEntry", fieldbackground=F, foreground=T, borderwidth=0, padding=6)
        st.configure("TCombobox", fieldbackground=F, background=F, foreground=T, arrowcolor=S, padding=4)
        st.map("TCombobox", fieldbackground=[("readonly", F)], foreground=[("readonly", T)])
        st.configure("Treeview", background=B, fieldbackground=B, foreground=T, rowheight=28, borderwidth=0,
                     font=self.f_norm)
        st.map("Treeview", background=[("selected", self.SEL)], foreground=[("selected", "#ffffff")])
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
        r.bind_all("<Control-f>", lambda e: (self.search_entry.focus_set(), self.search_entry.select_range(0, "end")))
        r.bind_all("<F5>", lambda e: self.refresh_feeds(False))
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
            p = Player(self.db.get("mpv_path"),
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
            self.root.after(300, lambda: messagebox.showwarning("Audio player not found", str(e)))
        self.pb.player = self.player

    def _on_status(self, st):
        self.pb.on_status(st)
        playing = not st.get("idle") and not st.get("paused")
        self.keepawake.set(playing and self.pb.current is not None)
        self.play_btn.configure(text="Pause" if playing else "Play")
        if not self.dragging:
            dur = st.get("dur") or 0
            self.scale.configure(to=max(1, dur))
            self.scale.set(st.get("pos") or 0)
        self.pos_var.set(fmt_time(st.get("pos")))
        self.dur_var.set(fmt_time(st.get("dur")))
        if st.get("buffering"):
            self.set_status("Buffering…")

    def _on_finished(self):
        res = self.pb.on_finished()
        if res == "RETRY":
            self._retry()
            return
        self._after_track_change()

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
        self.now_var.set(f"{ep['podcast_title']} — {ep['title']}" if ep else "Nothing playing")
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
        self.pb.next(mark_played=True)
        self._after_track_change()

    def toggle_video(self):
        on = self.db.get("video") == "0"
        self.db.set("video", "1" if on else "0")
        self.video_btn.configure(text="Video: on" if on else "Video: off")
        self.player.set_video(on)

    def toggle_pip(self):
        if self.db.get("video") == "0":
            self.toggle_video()
        self.pip_on = not self.pip_on
        self.player.set_pip(self.pip_on)
        self.set_status("Picture-in-picture on (small, always on top)" if self.pip_on else "Picture-in-picture off")

    def pb_speed(self, d):
        s = self.pb.set_speed(float(self.db.get("speed") or 1) + d)
        self.speed_var.set(f"{s:.1f}x")

    def _seek_release(self, e):
        self.dragging = False
        self.player.seek_abs(float(self.scale.get()))

    # ================= navigation =================
    def reload_nav(self, keep=False):
        cur = self.nav.selection()
        open_state = {k: self.nav.item(k, "open") for k in ("h:pl", "h:pod") if self.nav.exists(k)}
        self.nav.delete(*self.nav.get_children())
        n_up = len(self.db.playlist_episodes(UP_NEXT_ID))
        self.nav.insert("", "end", "pl:1", text=f"Up Next ({n_up})")
        self.nav.insert("", "end", "new", text="New episodes")
        self.nav.insert("", "end", "prog", text="In progress")
        self.nav.insert("", "end", "disc", text="Discover for you")
        self.nav.insert("", "end", "charts", text="Top charts")
        self.nav.insert("", "end", "h:pl", text="Playlists", open=open_state.get("h:pl", True), tags=("hdr",))
        for pl in self.db.playlists():
            if pl["id"] != UP_NEXT_ID:
                self.nav.insert("h:pl", "end", f"pl:{pl['id']}", text=f"{pl['name']} ({pl['n']})")
        self.nav.insert("h:pl", "end", "newpl", text="+ New playlist")
        pods = self.db.podcasts()
        self.nav.insert("", "end", "h:pod", text=f"Following ({len(pods)})", open=open_state.get("h:pod", True),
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
        return lambda parent: ttk.Button(parent, text=text, command=cmd).pack(side="left", padx=(0, 4))

    def _set_columns(self, kind):
        if kind == "ep":
            cols = ("podcast", "date", "len", "state")
            self.tree.configure(columns=cols, show="tree headings")
            self.tree.heading("#0", text="Episode")
            self.tree.column("#0", width=380, stretch=True)
            for c, t, w in (("podcast", "Podcast", 170), ("date", "Date", 80), ("len", "Length", 70),
                            ("state", "", 60)):
                self.tree.heading(c, text=t)
                self.tree.column(c, width=w, stretch=(c == "podcast"))
        else:
            cols = ("author", "genre", "info", "follow")
            self.tree.configure(columns=cols, show="tree headings")
            self.tree.heading("#0", text="Podcast")
            self.tree.column("#0", width=320, stretch=True)
            for c, t, w in (("author", "By", 170), ("genre", "Genre", 110), ("info", "", 150), ("follow", "", 44)):
                self.tree.heading(c, text=t)
                self.tree.column(c, width=w, stretch=(c == "author"), anchor="center" if c == "follow" else "w")

    def refresh_view(self, keep_selection=False):
        v = self.view
        if not v:
            return
        if v in ("disc", "charts", "search") and keep_selection:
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
            self.title_var.set("New episodes (unplayed, newest first)")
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
            iid = f"e{e['id']}"
            if self.tree.exists(iid):
                continue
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
                             tags=("following",) if mark == "✓" else ("follow",))
            self.rows[iid] = r

    def _update_follow_marks(self):
        feeds_followed, _ = self.db.followed_keys()
        for iid, r in self.rows.items():
            if iid.startswith("d") and self.tree.exists(iid):
                on = r["feed_url"] in feeds_followed
                self.tree.set(iid, "follow", "✓" if on else "+")
                self.tree.item(iid, tags=("following",) if on else ("follow",))

    def _tree_click(self, e):
        """Clicking the +/✓ cell follows or unfollows."""
        iid = self.tree.identify_row(e.y)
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
        self.title_var.set("Discover — top shows in the genres you follow")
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
        self.title_var.set("Top charts (refreshed daily)")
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
        if sel[0].startswith("d"):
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

    def export_opml(self):
        path = filedialog.asksaveasfilename(defaultextension=".opml", initialfile="podlite-subscriptions.opml")
        if path:
            opml.write_opml(path, self.db.podcasts())
            self.set_status("Exported subscriptions")

    def bug_report(self):
        note = simpledialog.askstring(
            "Bug report", "What went wrong? (optional — e.g. 'stopped around 2am')", parent=self.root) or ""
        desk = os.path.join(os.path.expanduser("~"), "Desktop")
        path = filedialog.asksaveasfilename(
            defaultextension=".zip", initialdir=desk if os.path.isdir(desk) else self.data_dir,
            initialfile=time.strftime("PodLite-bug-report-%Y%m%d-%H%M.zip"))
        if not path:
            return
        self.log.info("bug report requested: %s", note)
        for h in self.log.handlers:
            h.flush()
        try:
            make_bug_report(self.data_dir, self.db, path, getattr(self.player, "exe", "")
                            or find_mpv(self.db.get("mpv_path")), note)
            messagebox.showinfo("Bug report saved", f"Saved:\n{path}\n\nSend this zip to Claude.")
        except Exception as e:
            messagebox.showerror("Bug report", str(e))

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
                  ("episodes_per_feed", "Max episodes kept per feed")]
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
                  ("remove_played_from_up_next", "Remove finished episodes from Up Next")]
        cvars = {}
        for j, (k, label) in enumerate(checks, len(fields)):
            v = tk.BooleanVar(value=self.db.get(k) == "1")
            ttk.Checkbutton(f, text=label, variable=v).grid(row=j, column=0, columnspan=2, sticky="w")
            cvars[k] = v

        def save():
            old_mpv = self.db.get("mpv_path")
            for k, v in vars_.items():
                self.db.set(k, v.get().strip())
            for k, v in cvars.items():
                self.db.set(k, "1" if v.get() else "0")
            self.suggest_cache = None
            w.destroy()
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
                self.bg(lambda: updater.download_and_stage(upd), self._apply_update,
                        lambda e: messagebox.showerror("Update failed", str(e)))

        def fail(e):
            self.log.info("update check failed: %r", e)
            if manual:
                self.set_status("Update check failed")
        self.bg(updater.check, done, fail)

    def _apply_update(self, staged):
        self.log.info("applying update from %s", staged)
        updater.launch_swap_and_restart(staged)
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
            self.root.destroy()


def main():
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
