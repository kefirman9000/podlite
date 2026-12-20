package app.podlite

import android.Manifest
import android.app.Activity
import android.app.AlertDialog
import android.app.PictureInPictureParams
import android.content.res.Configuration
import android.util.Rational
import android.view.SurfaceView
import android.widget.FrameLayout
import android.content.ClipData
import android.content.ClipboardManager
import android.content.ComponentName
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.graphics.Typeface
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.PowerManager
import android.provider.Settings
import android.text.InputType
import android.text.TextUtils
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.view.inputmethod.EditorInfo
import android.view.inputmethod.InputMethodManager
import android.widget.BaseAdapter
import android.widget.Button
import android.widget.EditText
import android.widget.HorizontalScrollView
import android.widget.LinearLayout
import android.widget.ListView
import android.widget.ScrollView
import android.widget.SeekBar
import android.widget.TextView
import android.widget.Toast
import androidx.core.content.ContextCompat
import androidx.core.content.FileProvider
import androidx.media3.common.C
import androidx.media3.session.MediaController
import androidx.media3.session.SessionToken
import com.google.common.util.concurrent.ListenableFuture
import java.text.SimpleDateFormat
import java.util.Calendar
import java.util.Date
import java.util.Locale

class MainActivity : Activity() {

    // ---------- colors ----------
    private var bgC = Color.parseColor("#121212")
    private var barC = Color.parseColor("#1C1C1C")
    private var textC = Color.parseColor("#E6E6E6")
    private var subC = Color.parseColor("#8C8C8C")
    private var divC = Color.parseColor("#262626")
    private var stripeC = Color.parseColor("#1A1A1A")
    private var accent = Color.parseColor("#39FF14")
    private var nightOwl = false

    private val ACCENTS = listOf("Neon green" to "#39FF14", "Electric blue" to "#2EA8FF", "Hot pink" to "#FF2E88",
        "Orange" to "#FF7A2E", "Purple" to "#A259FF", "Yellow" to "#FFD60A", "Red" to "#FF3B3B",
        "Cyan" to "#00E5D4", "White" to "#F2F2F2")

    /** Normal dark theme, or Night Owl: pure black, dim red everything, screen dimmed. */
    private fun loadPalette() {
        nightOwl = db.setting("night_owl") == "1"
        if (nightOwl) {
            bgC = Color.BLACK; barC = Color.parseColor("#080303"); divC = Color.parseColor("#160606")
            stripeC = Color.parseColor("#0A0404")
            textC = Color.parseColor("#A33A3A"); subC = Color.parseColor("#5E2121"); accent = Color.parseColor("#C02A2A")
        } else {
            accent = try { Color.parseColor(db.setting("accent")) } catch (e: Exception) { Color.parseColor("#39FF14") }
        }
        window.statusBarColor = bgC
        window.navigationBarColor = bgC
        window.decorView.setBackgroundColor(bgC)
        window.attributes = window.attributes.apply {
            screenBrightness = if (nightOwl) 0.02f else android.view.WindowManager.LayoutParams.BRIGHTNESS_OVERRIDE_NONE
        }
        WidgetUi.push(this) // the home-screen widget follows Night Owl too
    }

    private lateinit var db: Db
    private lateinit var charts: ChartCache
    private val ui = Handler(Looper.getMainLooper())
    private var controllerFuture: ListenableFuture<MediaController>? = null
    private var controller: MediaController? = null
    private val pending = mutableListOf<() -> Unit>()
    private var destroyed = false

    private lateinit var tabsScroll: HorizontalScrollView
    private lateinit var bar: LinearLayout
    private lateinit var videoFrame: FrameLayout
    private lateinit var surface: SurfaceView
    private lateinit var pipBtn: Button
    private lateinit var vizView: VizView
    private var hasVideo = false
    private var videoBig = false
    private lateinit var tabs: LinearLayout
    private lateinit var header: LinearLayout
    private lateinit var list: ListView
    private lateinit var nowText: TextView
    private lateinit var timeText: TextView
    private lateinit var seek: SeekBar
    private lateinit var playBtn: Button
    private lateinit var speedBtn: Button
    private var seeking = false

    private sealed class Screen {
        object UpNext : Screen(); object New : Screen(); object Shows : Screen(); object Playlists : Screen()
        object Charts : Screen(); object Discover : Screen(); object Search : Screen(); object Radio : Screen()
        data class Show(val id: Long) : Screen()
        data class PlaylistS(val id: Long) : Screen()
    }

    private val VIDEO_EXT = Regex("\\.(mp4|m4v|mov|webm|mkv)(\\?|$)", RegexOption.IGNORE_CASE)

    private var screen: Screen = Screen.New
    private val backStack = ArrayDeque<Screen>()
    private var searchText = ""
    private var searchResults: List<DirItem>? = null
    private var episodeResults: List<Episode>? = null
    private var discoverCache: List<DirItem>? = null
    private var chartGenre = ""
    private var refreshing = 0

    // ---------- list rows ----------
    private class Row(val title: String, val sub: String = "", val right: String = "", val bold: Boolean = false,
                      val dim: Boolean = false, val tap: (() -> Unit)? = null, val long: (() -> Unit)? = null,
                      val rightTap: (() -> Unit)? = null)

    private var rows: List<Row> = emptyList()

    private val adapter = object : BaseAdapter() {
        override fun getCount() = rows.size
        override fun getItem(p: Int): Any = rows[p]
        override fun getItemId(p: Int) = p.toLong()
        override fun getView(p: Int, convert: View?, parent: ViewGroup): View {
            val v = (convert as? LinearLayout) ?: LinearLayout(this@MainActivity).apply {
                orientation = LinearLayout.VERTICAL
                setPadding(dp(14), dp(10), dp(14), dp(10))
                addView(LinearLayout(context).apply {
                    orientation = LinearLayout.HORIZONTAL
                    addView(TextView(context).apply { textSize = 16f; maxLines = 2; ellipsize = TextUtils.TruncateAt.END },
                        LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
                    addView(TextView(context).apply { textSize = 13f; setTextColor(subC); setPadding(dp(8), 0, 0, 0) })
                })
                addView(TextView(context).apply { textSize = 13f; setTextColor(subC); maxLines = 1; ellipsize = TextUtils.TruncateAt.END })
            }
            val r = rows[p]
            v.setBackgroundColor(if (p % 2 == 1) stripeC else Color.TRANSPARENT)
            val line = v.getChildAt(0) as LinearLayout
            (line.getChildAt(0) as TextView).apply {
                text = r.title
                setTextColor(if (r.dim) subC else if (r.bold) accent else textC)
                setTypeface(null, if (r.bold) Typeface.BOLD else Typeface.NORMAL)
            }
            (line.getChildAt(1) as TextView).apply {
                text = r.right
                val act = r.rightTap
                if (act != null) {
                    textSize = 22f
                    setTextColor(if (r.right == "+" || r.right == "★") accent else subC)
                    setPadding(dp(18), 0, dp(4), 0)
                    setOnClickListener { act() }
                } else {
                    textSize = 13f
                    setTextColor(subC)
                    setPadding(dp(8), 0, 0, 0)
                    setOnClickListener(null)
                    isClickable = false
                }
            }
            (v.getChildAt(1) as TextView).apply { text = r.sub; visibility = if (r.sub.isEmpty()) View.GONE else View.VISIBLE }
            return v
        }
    }

    // ================= lifecycle =================
    override fun onCreate(savedInstanceState: Bundle?) {
        db = Db.get(this)
        // must be set before the window is created so seek bar, fields, dialogs etc. pick up the red palette
        NightOwlSchedule.apply(db)
        if (db.setting("night_owl") == "1") setTheme(R.style.PodTheme_NightOwl)
        super.onCreate(savedInstanceState)
        charts = ChartCache(this)
        loadPalette()
        buildUi()
        show(Screen.New, push = false)
        connect()
        if (Build.VERSION.SDK_INT >= 33 &&
            checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS), 1)
        }
        refreshFeeds(staleOnly = true)
        val cc = db.setting("country")
        App.bg.execute { val n = charts.refreshAllStale(cc); if (n > 0) AppLog.i("daily charts updated: $n") }
        ui.post(updater)
        if (System.currentTimeMillis() - (db.setting("last_update_check").toLongOrNull() ?: 0L) > 12 * 3600_000L) {
            checkUpdate(manual = false)
        }
    }

    // ================= updates =================
    private fun checkUpdate(manual: Boolean) {
        db.setSetting("last_update_check", System.currentTimeMillis().toString())
        if (manual) toast("Checking for updates…")
        App.bg.execute {
            val u = try { Updater.check(this) } catch (e: Exception) {
                AppLog.w("update check failed: $e")
                if (manual) onUi { toast("Update check failed") }
                return@execute
            }
            onUi {
                if (u == null) { if (manual) toast("You're on the latest build (${Updater.currentBuild(this)})") }
                else AlertDialog.Builder(this).setTitle("Update available")
                    .setMessage("Build ${u.build} is out (you have ${Updater.currentBuild(this)}). Download and install it now? " +
                            "Playback position and your library are kept.")
                    .setPositiveButton("Update") { _, _ -> installUpdate(u) }
                    .setNegativeButton("Later", null).show()
            }
        }
    }

    private fun installUpdate(u: Updater.Update) {
        if (Build.VERSION.SDK_INT >= 26 && !packageManager.canRequestPackageInstalls()) {
            toast("Allow PodLite to install updates, then tap Update again")
            startActivity(Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:$packageName")))
            pendingUpdate = u
            return
        }
        toast("Downloading build ${u.build}…")
        bg {
            val f = Updater.download(this, u)
            onUi { startActivity(Updater.installIntent(this, f)) }
        }
    }

    private var pendingUpdate: Updater.Update? = null

    override fun onStart() {
        super.onStart()
        started = true
        Viz.active = db.setting("viz") == "1"
        applyVideo()
    }

    override fun onStop() {
        super.onStop()
        started = false
        if (!(Build.VERSION.SDK_INT >= 24 && isInPictureInPictureMode)) Viz.active = false
        applyVideo()
    }

    // ================= video & picture-in-picture =================
    private fun videoWanted(): Boolean {
        if (db.setting("video") == "0") return false
        val pip = Build.VERSION.SDK_INT >= 24 && isInPictureInPictureMode
        return pip || started
    }

    private var started = false

    /** Decode video only while it can be seen; otherwise play audio only. */
    private fun applyVideo() {
        val c = controller ?: return
        val want = videoWanted()
        val cur = c.trackSelectionParameters
        if (cur.disabledTrackTypes.contains(C.TRACK_TYPE_VIDEO) == !want) return
        c.trackSelectionParameters = cur.buildUpon().setTrackTypeDisabled(C.TRACK_TYPE_VIDEO, !want).build()
        AppLog.i("video decoding ${if (want) "on" else "off"}")
    }

    private fun aspect(): Rational {
        val vs = controller?.videoSize
        val w = vs?.width ?: 16
        val h = vs?.height ?: 9
        val r = if (w > 0 && h > 0) w.toFloat() / h else 16f / 9f
        val clamped = r.coerceIn(0.42f, 2.38f)
        return Rational((clamped * 1000).toInt(), 1000)
    }

    private fun enterPip() {
        if (Build.VERSION.SDK_INT < 26 || !hasVideo) return
        try {
            enterPictureInPictureMode(PictureInPictureParams.Builder().setAspectRatio(aspect()).build())
        } catch (e: Exception) {
            AppLog.w("PiP failed: $e"); toast("Picture-in-picture not available")
        }
    }

    override fun onUserLeaveHint() {
        super.onUserLeaveHint()
        if (hasVideo && controller?.isPlaying == true && db.setting("pip_auto") != "0") enterPip()
    }

    override fun onPictureInPictureModeChanged(inPip: Boolean, newConfig: Configuration) {
        super.onPictureInPictureModeChanged(inPip, newConfig)
        val vis = if (inPip) View.GONE else View.VISIBLE
        tabsScroll.visibility = vis; header.visibility = vis; list.visibility = vis; bar.visibility = vis
        layoutVideo()
        applyVideo()
    }

    private fun layoutVideo() {
        val pip = Build.VERSION.SDK_INT >= 24 && isInPictureInPictureMode
        videoFrame.visibility = if (hasVideo || pip) View.VISIBLE else View.GONE
        val lp = videoFrame.layoutParams as LinearLayout.LayoutParams
        if (pip || videoBig) {
            lp.height = 0; lp.weight = 1f
            list.visibility = if (pip || videoBig) View.GONE else View.VISIBLE
        } else {
            val w = resources.displayMetrics.widthPixels
            lp.height = (w / aspect().toFloat()).toInt().coerceAtMost(resources.displayMetrics.heightPixels / 2)
            lp.weight = 0f
            list.visibility = View.VISIBLE
        }
        videoFrame.layoutParams = lp
    }

    override fun onDestroy() {
        destroyed = true
        ui.removeCallbacksAndMessages(null)
        controllerFuture?.let { MediaController.releaseFuture(it) }
        super.onDestroy()
    }

    /** Re-check the Night Owl schedule every minute while the app is on screen. */
    private val owlTick = object : Runnable {
        override fun run() {
            if (NightOwlSchedule.apply(db) || (db.setting("night_owl") == "1") != nightOwl) { recreate(); return }
            ui.postDelayed(this, 60_000)
        }
    }

    override fun onPause() {
        super.onPause()
        ui.removeCallbacks(owlTick)
    }

    override fun onResume() {
        super.onResume()
        if (NightOwlSchedule.apply(db) || (db.setting("night_owl") == "1") != nightOwl) { recreate(); return }
        ui.postDelayed(owlTick, 60_000)
        pendingUpdate?.let { u ->
            if (packageManager.canRequestPackageInstalls()) { pendingUpdate = null; installUpdate(u) }
        }
        if (screen !is Screen.Charts && screen !is Screen.Discover && screen !is Screen.Search && screen !is Screen.Radio) render()
    }

    @Deprecated("Deprecated in Java")
    override fun onBackPressed() {
        if (backStack.isNotEmpty()) show(backStack.removeLast(), push = false)
        else @Suppress("DEPRECATION") super.onBackPressed()
    }

    private fun connect() {
        val token = SessionToken(this, ComponentName(this, PlaybackService::class.java))
        val f = MediaController.Builder(this, token).buildAsync()
        controllerFuture = f
        f.addListener({
            try {
                controller = f.get()
                controller?.setVideoSurfaceView(surface)
                applyVideo()
                pending.forEach { it() }
                pending.clear()
            } catch (e: Exception) {
                AppLog.e("controller connect failed", e)
            }
        }, ContextCompat.getMainExecutor(this))
    }

    /** Run once the playback service is up. */
    private fun withService(fn: (PlaybackService) -> Unit) {
        val s = PlaybackService.instance
        if (s != null && controller != null) fn(s)
        else pending += { PlaybackService.instance?.let(fn) }
    }

    // ================= UI =================
    private fun dp(v: Int) = (v * resources.displayMetrics.density).toInt()

    private fun btn(label: String, onClick: () -> Unit) = Button(this).apply {
        text = label
        isAllCaps = false
        textSize = 14f
        setTextColor(textC)
        setBackgroundColor(Color.TRANSPARENT)
        minWidth = 0; minimumWidth = 0
        setPadding(dp(10), dp(6), dp(10), dp(6))
        setOnClickListener { onClick() }
    }

    private fun buildUi() {
        val root = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL; setBackgroundColor(bgC) }
        root.fitsSystemWindows = true

        tabs = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL; setPadding(dp(4), dp(4), dp(4), 0) }
        tabsScroll = HorizontalScrollView(this).apply { isHorizontalScrollBarEnabled = false; addView(tabs) }
        root.addView(tabsScroll)

        header = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL
            setPadding(dp(10), 0, dp(6), 0)
        }
        root.addView(header)

        surface = SurfaceView(this)
        videoFrame = FrameLayout(this).apply {
            setBackgroundColor(Color.BLACK)
            visibility = View.GONE
            addView(surface, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT, Gravity.CENTER))
            setOnClickListener { videoBig = !videoBig; layoutVideo() }
        }
        root.addView(videoFrame, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(200)))

        list = ListView(this).apply {
            adapter = this@MainActivity.adapter
            divider = android.graphics.drawable.ColorDrawable(divC)
            dividerHeight = 1
            setOnItemClickListener { _, _, p, _ -> rows.getOrNull(p)?.tap?.invoke() }
            setOnItemLongClickListener { _, _, p, _ -> rows.getOrNull(p)?.long?.let { it(); true } ?: false }
        }
        root.addView(list, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f))

        bar = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL; setBackgroundColor(barC); setPadding(dp(10), dp(6), dp(10), dp(4))
        }
        nowText = TextView(this).apply {
            textSize = 14f; setTextColor(textC); maxLines = 1; ellipsize = TextUtils.TruncateAt.END
            text = "Nothing playing"
            setOnClickListener { showNowPlayingNotes() }
        }
        bar.addView(nowText)
        vizView = VizView(this, accent) { controller?.isPlaying == true }
        bar.addView(vizView, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(22)).apply { topMargin = dp(4) })
        vizView.visibility = if (db.setting("viz") == "1") View.VISIBLE else View.GONE
        val seekRow = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL }
        seek = SeekBar(this).apply {
            max = 1000
            progressTintList = android.content.res.ColorStateList.valueOf(accent)
            thumbTintList = android.content.res.ColorStateList.valueOf(accent)
            progressBackgroundTintList = android.content.res.ColorStateList.valueOf(divC)
            setOnSeekBarChangeListener(object : SeekBar.OnSeekBarChangeListener {
                override fun onProgressChanged(s: SeekBar, p: Int, fromUser: Boolean) {}
                override fun onStartTrackingTouch(s: SeekBar) { seeking = true }
                override fun onStopTrackingTouch(s: SeekBar) {
                    seeking = false
                    val c = controller ?: return
                    val d = c.duration
                    if (d != C.TIME_UNSET && d > 0) c.seekTo(d * s.progress / 1000)
                }
            })
        }
        seekRow.addView(seek, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
        timeText = TextView(this).apply { textSize = 12f; setTextColor(subC); text = "0:00 / 0:00" }
        seekRow.addView(timeText)
        bar.addView(seekRow)
        val ctl = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER }
        val back = db.setting("skip_back")
        val fwd = db.setting("skip_forward")
        ctl.addView(btn("Back") { withService { it.skipToPrevious(); render() } })
        ctl.addView(btn("−$back") { controller?.seekBack() })
        playBtn = btn("▶") { togglePlay() }.apply { textSize = 20f; setTextColor(accent) }
        ctl.addView(playBtn)
        ctl.addView(btn("+$fwd") { controller?.seekForward() })
        ctl.addView(btn("Next") { withService { it.skipToNext(); render() } })
        speedBtn = btn(db.setting("speed") + "x") { pickSpeed() }
        ctl.addView(speedBtn)
        pipBtn = btn("PiP") { enterPip() }.apply { visibility = View.GONE }
        ctl.addView(pipBtn)
        bar.addView(ctl)
        root.addView(bar)
        setContentView(root)
        buildTabs()
    }

    private fun buildTabs() {
        tabs.removeAllViews()
        val items = listOf("Up Next" to Screen.UpNext, "New" to Screen.New, "Shows" to Screen.Shows,
            "Playlists" to Screen.Playlists, "Radio" to Screen.Radio, "Charts" to Screen.Charts,
            "Discover" to Screen.Discover, "Search" to Screen.Search)
        for ((label, s) in items) {
            val active = screen::class == s::class ||
                (screen is Screen.Show && s is Screen.Shows) || (screen is Screen.PlaylistS && s is Screen.Playlists)
            tabs.addView(btn(label) { show(s) }.apply {
                setTextColor(if (active) accent else subC)
                setTypeface(null, if (active) Typeface.BOLD else Typeface.NORMAL)
            })
        }
        tabs.addView(btn(if (nightOwl) "☾" else "☽") {
            db.setSetting("night_owl", if (nightOwl) "0" else "1"); recreate()
        }.apply { setTextColor(if (nightOwl) accent else subC) })
        tabs.addView(btn("⋯") { menu() }.apply { setTextColor(subC) })
    }

    private fun setHeader(title: String, vararg actions: Pair<String, () -> Any?>) {
        header.removeAllViews()
        header.addView(TextView(this).apply {
            text = title; textSize = 13f; setTextColor(subC); maxLines = 1; ellipsize = TextUtils.TruncateAt.END
        }, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
        for ((label, fn) in actions) header.addView(btn(label) { fn() }.apply { textSize = 13f; setTextColor(accent) })
    }

    private fun setRows(r: List<Row>, keepScroll: Boolean = true) {
        val first = list.firstVisiblePosition
        val top = list.getChildAt(0)?.top ?: 0
        rows = r
        adapter.notifyDataSetChanged()
        if (keepScroll) list.setSelectionFromTop(first, top) else list.setSelection(0)
    }

    private fun show(s: Screen, push: Boolean = true) {
        if (push && s != screen) {
            backStack.addLast(screen)
            if (backStack.size > 20) backStack.removeFirst()
        }
        val changed = s != screen
        screen = s
        buildTabs()
        render(keepScroll = !changed)
    }

    private fun toast(msg: String) = Toast.makeText(this, msg, Toast.LENGTH_SHORT).show()

    private fun bg(work: () -> Unit) = App.bg.execute {
        try { work() } catch (e: Exception) {
            AppLog.w("bg failed: $e")
            runOnUiThread { if (!destroyed) toast("Error: ${e.message ?: e.javaClass.simpleName}") }
        }
    }

    private fun onUi(fn: () -> Unit) = runOnUiThread { if (!destroyed) fn() }

    // ================= screens =================
    private fun render(keepScroll: Boolean = true) {
        when (val s = screen) {
            Screen.UpNext -> {
                val eps = db.playlistEpisodes(Db.UP_NEXT)
                setHeader("Up Next · ${eps.size}", "Play" to { eps.firstOrNull()?.let { play(it.id, null) } },
                    "Clear" to { confirm("Clear Up Next?") { db.clearPlaylist(Db.UP_NEXT); changedQueue() } })
                setRows(episodeRows(eps, Db.UP_NEXT, showPodcast = true), keepScroll)
            }
            Screen.New -> {
                setHeader(if (refreshing > 0) "Refreshing $refreshing…" else "New episodes",
                    "Refresh" to { refreshFeeds(false) })
                setRows(episodeRows(db.newEpisodes(), null, showPodcast = true), keepScroll)
            }
            Screen.Shows -> {
                val pods = db.podcasts()
                setHeader("Following · ${pods.size}", "Add URL" to { addFeedUrl() })
                setRows(pods.map { p ->
                    Row(p.title.ifEmpty { p.feedUrl }, p.author, if (p.unplayed > 0) "${p.unplayed}" else "",
                        tap = { show(Screen.Show(p.id)) }, long = { showMenu(p) })
                }.ifEmpty { listOf(Row("Not following anything yet", "Try Charts, Discover or Search", dim = true)) },
                    keepScroll)
            }
            is Screen.Show -> {
                val p = db.podcast(s.id) ?: run { show(Screen.Shows, push = false); return }
                setHeader(p.title, "Refresh" to { refreshFeeds(false, listOf(p.id)) }, "⋯" to { showMenu(p) })
                setRows(episodeRows(db.episodesFor(p.id), null, showPodcast = false), keepScroll)
            }
            Screen.Playlists -> {
                setHeader("Playlists", "New" to { newPlaylist(null) })
                setRows(db.playlists().map { pl ->
                    Row(pl.name, right = "${pl.count}", bold = pl.builtin,
                        tap = { show(if (pl.id == Db.UP_NEXT) Screen.UpNext else Screen.PlaylistS(pl.id)) },
                        long = { if (!pl.builtin) playlistMenu(pl) })
                }, keepScroll)
            }
            is Screen.PlaylistS -> {
                val pl = db.playlist(s.id) ?: run { show(Screen.Playlists, push = false); return }
                val eps = db.playlistEpisodes(pl.id)
                setHeader("${pl.name} · ${eps.size}", "Play" to { eps.firstOrNull()?.let { play(it.id, pl.id) } },
                    "⋯" to { playlistMenu(pl) })
                setRows(episodeRows(eps, pl.id, showPodcast = true), keepScroll)
            }
            Screen.Charts -> renderCharts(force = false)
            Screen.Discover -> renderDiscover(force = false)
            Screen.Search -> renderSearch()
            Screen.Radio -> renderRadio(null)
        }
    }

    private fun fmtTime(sec: Long): String {
        val h = sec / 3600; val m = (sec % 3600) / 60; val s = sec % 60
        return if (h > 0) "%d:%02d:%02d".format(h, m, s) else "%d:%02d".format(m, s)
    }

    private val yearNow = Calendar.getInstance().get(Calendar.YEAR)
    private fun fmtDate(ms: Long): String {
        if (ms <= 0) return ""
        val c = Calendar.getInstance().apply { timeInMillis = ms }
        return SimpleDateFormat(if (c.get(Calendar.YEAR) == yearNow) "MMM d" else "MMM d, yyyy", Locale.getDefault()).format(Date(ms))
    }

    private fun episodeRows(eps: List<Episode>, playlist: Long?, showPodcast: Boolean): List<Row> {
        if (eps.isEmpty()) return listOf(Row(
            if (playlist != null) "Empty — long-press an episode anywhere to add it" else "Nothing here yet", dim = true))
        val cur = PlaybackService.instance?.currentId
        return eps.map { e ->
            val state = when {
                e.id == cur -> "▶"
                e.played -> "✓"
                e.positionMs > 5000 && e.duration > 0 -> "${(100 * e.positionMs / 1000 / e.duration).coerceIn(1L, 99L)}%"
                else -> ""
            }
            val sub = listOfNotNull(if (showPodcast) e.podcastTitle else null, fmtDate(e.pubTs).ifEmpty { null },
                if (e.duration > 0) fmtTime(e.duration) else null,
                if (VIDEO_EXT.containsMatchIn(e.audioUrl)) "video" else null,
                if (Downloads.local(this, e.id) != null) "saved" else null).joinToString(" · ")
            Row(e.title, sub, state, bold = e.id == cur, dim = e.played && e.id != cur,
                tap = { play(e.id, playlist?.takeIf { it != Db.UP_NEXT }) },
                long = { episodeMenu(e, playlist) })
        }
    }

    private fun dirRows(items: List<DirItem>, whyCol: Boolean): List<Row> {
        val followed = db.podcasts().map { it.feedUrl }.toSet()
        return items.mapIndexed { i, d ->
            val following = d.feedUrl in followed
            Row("${i + 1}. ${d.title}", listOf(d.author, if (whyCol && d.why.isNotEmpty()) d.why else d.genre)
                .filter { it.isNotEmpty() }.joinToString(" · "),
                if (following) "✓" else "+", tap = { dirDialog(d) }, long = { dirDialog(d) },
                rightTap = {
                    if (!following) follow(d)
                    else db.podcastByFeed(d.feedUrl)?.let { p ->
                        confirm("Unfollow ${p.title}?") { db.removePodcast(p.id); rerenderDir() }
                    }
                })
        }
    }

    private fun renderCharts(force: Boolean) {
        val name = Directory.GENRES.firstOrNull { it.first == chartGenre }?.second ?: "All podcasts"
        val cc = db.setting("country")
        val gid = chartGenre
        val cached = charts.cached(cc, gid)
        val stamp = cached?.let { " · " + SimpleDateFormat("MMM d", Locale.getDefault()).format(Date(it.second)) } ?: ""
        setHeader("Top: $name$stamp", "Genre" to { pickGenre() }, "Update" to { renderCharts(true) })
        if (cached != null) setRows(dirRows(cached.first, false), keepScroll = !force)
        else setRows(listOf(Row("Loading…", dim = true)))
        if (cached == null || force || charts.isStale(cc, gid)) {
            bg {
                val (r, _) = charts.get(cc, gid, force = true)
                onUi { if (screen is Screen.Charts && chartGenre == gid) setRows(dirRows(r, false), keepScroll = false) }
            }
        }
    }

    // ================= radio =================
    private var radioTag = "Popular"
    private var radioList: List<Station>? = null
    private var radioKey = ""

    private fun renderRadio(query: String?) {
        header.removeAllViews()
        val input = EditText(this).apply {
            hint = "Find stations"; setTextColor(textC); setHintTextColor(subC); textSize = 15f; isSingleLine = true
            imeOptions = EditorInfo.IME_ACTION_SEARCH
        }
        val go = {
            val q = input.text.toString().trim()
            (getSystemService(INPUT_METHOD_SERVICE) as InputMethodManager).hideSoftInputFromWindow(input.windowToken, 0)
            if (q.isNotEmpty()) renderRadio(q)
        }
        input.setOnEditorActionListener { _, id, _ -> if (id == EditorInfo.IME_ACTION_SEARCH) { go(); true } else false }
        header.addView(input, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
        header.addView(btn(if (query != null) "Search" else radioTag) {
            AlertDialog.Builder(this).setTitle("Stations").setItems(Radio.TAGS.toTypedArray()) { _, i ->
                radioTag = Radio.TAGS[i]; renderRadio(null)
            }.show()
        }.apply { setTextColor(accent); textSize = 13f })
        val key = query?.let { "q:$it" } ?: radioTag
        if (query == null && radioTag == "Favorites") {
            radioList = db.radioFavs(); radioKey = key
            setRows(stationRows(radioList!!).ifEmpty { listOf(Row("No favorites yet — tap ☆ on a station", dim = true)) })
            return
        }
        val cached = radioList
        if (cached != null && radioKey == key) { setRows(stationRows(cached)); return }
        setRows(listOf(Row("Loading stations…", dim = true)))
        bg {
            val res = when {
                query != null -> Radio.search(query)
                radioTag == "Popular" -> Radio.top()
                else -> Radio.byTag(radioTag)
            }
            onUi {
                radioList = res; radioKey = key
                if (screen is Screen.Radio) setRows(stationRows(res).ifEmpty { listOf(Row("No stations found", dim = true)) },
                    keepScroll = false)
            }
        }
    }

    private fun stationRows(list: List<Station>): List<Row> {
        val favs = db.radioFavIds()
        val playing = PlaybackService.instance?.station?.uuid
        return list.map { st ->
            val sub = listOf(st.tags, st.country, listOf(st.codec, if (st.bitrate > 0) "${st.bitrate}k" else "")
                .filter { it.isNotEmpty() }.joinToString(" ")).filter { it.isNotEmpty() }.joinToString(" · ")
            Row(st.name, sub, if (st.uuid in favs) "★" else "☆", bold = st.uuid == playing,
                tap = { withService { s -> s.playStation(st); Radio.click(st.uuid); rerenderDir() } },
                long = { withService { s -> s.playStation(st); rerenderDir() } },
                rightTap = {
                    if (st.uuid in favs) db.removeRadioFav(st.uuid) else { db.addRadioFav(st); toast("Saved ${st.name}") }
                    if (radioTag == "Favorites" && radioKey == "Favorites") radioList = db.radioFavs()
                    rerenderDir()
                })
        }
    }

    private fun pickGenre() {
        AlertDialog.Builder(this).setTitle("Genre")
            .setItems(Directory.GENRES.map { it.second }.toTypedArray()) { _, i ->
                chartGenre = Directory.GENRES[i].first
                renderCharts(false)
            }.show()
    }

    private fun renderDiscover(force: Boolean) {
        setHeader("Top shows in genres you follow", "Refresh" to { renderDiscover(true) })
        val c = discoverCache
        if (c != null && !force) { setRows(dirRows(c, true)); return }
        setRows(listOf(Row("Finding suggestions…", dim = true)))
        val pods = db.podcasts()
        val cc = db.setting("country")
        bg {
            val res = Directory.suggestions(pods, cc, charts)
            onUi {
                discoverCache = res
                if (screen is Screen.Discover) setRows(dirRows(res, true), keepScroll = false)
            }
        }
    }

    private fun renderSearch() {
        header.removeAllViews()
        val input = EditText(this).apply {
            setText(searchText); hint = "Search podcasts or paste a feed URL"; setTextColor(textC); setHintTextColor(subC)
            textSize = 15f; isSingleLine = true; imeOptions = EditorInfo.IME_ACTION_SEARCH
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
        }
        val go = { mine: Boolean ->
            searchText = input.text.toString().trim()
            (getSystemService(INPUT_METHOD_SERVICE) as InputMethodManager).hideSoftInputFromWindow(input.windowToken, 0)
            doSearch(mine)
        }
        input.setOnEditorActionListener { _, id, _ -> if (id == EditorInfo.IME_ACTION_SEARCH) { go(false); true } else false }
        header.addView(input, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
        header.addView(btn("Shows") { go(false) }.apply { setTextColor(accent); textSize = 13f })
        header.addView(btn("Mine") { go(true) }.apply { setTextColor(accent); textSize = 13f })
        val e = episodeResults
        val s = searchResults
        setRows(when {
            e != null -> episodeRows(e, null, true)
            s != null -> dirRows(s, false).ifEmpty { listOf(Row("No results", dim = true)) }
            else -> listOf(Row("Shows = podcast directory · Mine = your episodes", dim = true))
        })
    }

    private fun doSearch(mine: Boolean) {
        val q = searchText
        if (q.isEmpty()) return
        if (q.startsWith("http://") || q.startsWith("https://")) { follow(DirItem("", "", "", q, "", "", 0)); return }
        if (mine) {
            episodeResults = db.searchEpisodes(q); searchResults = null; renderSearch(); return
        }
        episodeResults = null
        setRows(listOf(Row("Searching…", dim = true)))
        val cc = db.setting("country")
        bg {
            val r = Directory.search(q, cc)
            onUi { searchResults = r; if (screen is Screen.Search) renderSearch() }
        }
    }

    // ================= dialogs & menus =================
    private fun confirm(msg: String, yes: () -> Unit) {
        AlertDialog.Builder(this).setMessage(msg).setPositiveButton("OK") { _, _ -> yes() }
            .setNegativeButton("Cancel", null).show()
    }

    private fun menuDialog(title: String, items: List<Pair<String, () -> Any?>>) {
        AlertDialog.Builder(this).setTitle(title)
            .setItems(items.map { it.first }.toTypedArray()) { _, i -> items[i].second() }.show()
    }

    private fun textDialog(title: String, body: String) {
        val tv = TextView(this).apply {
            text = body; setTextIsSelectable(true); textSize = 14f; setPadding(dp(20), dp(12), dp(20), dp(12))
        }
        AlertDialog.Builder(this).setTitle(title).setView(ScrollView(this).apply { addView(tv) })
            .setPositiveButton("Close", null).show()
    }

    private fun episodeMenu(e: Episode, playlist: Long?) {
        val items = mutableListOf<Pair<String, () -> Any?>>(
            "Play" to { play(e.id, playlist?.takeIf { it != Db.UP_NEXT }) },
            "Play next" to { queueNext(e.id) },
            "Add to end of Up Next" to { db.addToPlaylist(Db.UP_NEXT, listOf(e.id)); changedQueue(); toast("Added to Up Next") },
            "Add to playlist…" to { addToPlaylistDialog(e.id) },
            (if (e.played) "Mark unplayed" else "Mark played") to { db.setPlayed(e.id, !e.played); changedQueue() },
            "Show notes" to { textDialog(e.title, "${e.podcastTitle} · ${fmtDate(e.pubTs)}\n\n${e.description}") },
        )
        if (playlist != null) {
            items += "Move up" to { db.move(playlist, e.id, -1); changedQueue() }
            items += "Move down" to { db.move(playlist, e.id, 1); changedQueue() }
            items += "Move to top" to { db.move(playlist, e.id, -10_000); changedQueue() }
            items += "Remove from list" to { db.removeFromPlaylist(playlist, e.id); changedQueue() }
        }
        menuDialog(e.title, items)
    }

    private fun queueNext(id: Long) {
        val cur = PlaybackService.instance?.currentId
        db.insertAfter(Db.UP_NEXT, id, cur?.takeIf { db.contains(Db.UP_NEXT, it) })
        changedQueue()
        toast("Plays next")
    }

    private fun addToPlaylistDialog(id: Long) {
        val pls = db.playlists()
        val names = pls.map { it.name } + "+ New playlist…"
        AlertDialog.Builder(this).setTitle("Add to")
            .setItems(names.toTypedArray()) { _, i ->
                if (i < pls.size) { db.addToPlaylist(pls[i].id, listOf(id)); changedQueue(); toast("Added to ${pls[i].name}") }
                else newPlaylist(id)
            }.show()
    }

    private fun askText(title: String, initial: String = "", hintText: String = "", done: (String) -> Unit) {
        val input = EditText(this).apply { setText(initial); hint = hintText; isSingleLine = true }
        val wrap = LinearLayout(this).apply { setPadding(dp(20), dp(8), dp(20), 0); addView(input,
            LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT)) }
        AlertDialog.Builder(this).setTitle(title).setView(wrap)
            .setPositiveButton("OK") { _, _ -> input.text.toString().trim().takeIf { it.isNotEmpty() }?.let(done) }
            .setNegativeButton("Cancel", null).show()
    }

    private fun newPlaylist(addEpisode: Long?) = askText("New playlist") { name ->
        val id = db.createPlaylist(name)
        addEpisode?.let { db.addToPlaylist(id, listOf(it)); toast("Added to $name") }
        render()
    }

    private fun playlistMenu(pl: Playlist) {
        if (pl.builtin) return
        menuDialog(pl.name, listOf(
            "Play from start" to { db.nextInPlaylist(pl.id, null)?.let { play(it, pl.id) } },
            "Rename" to { askText("Rename", pl.name) { db.renamePlaylist(pl.id, it); render() } },
            "Clear" to { confirm("Remove all episodes from ${pl.name}?") { db.clearPlaylist(pl.id); changedQueue() } },
            "Delete" to { confirm("Delete ${pl.name}?") { db.deletePlaylist(pl.id); show(Screen.Playlists, push = false) } },
        ))
    }

    private fun showMenu(p: Podcast) {
        menuDialog(p.title, listOf(
            "About" to { textDialog(p.title, "${p.author}\n\n${p.description}\n\n${p.feedUrl}") },
            "Refresh" to { refreshFeeds(false, listOf(p.id)) },
            "Add all unplayed to Up Next" to {
                db.addToPlaylist(Db.UP_NEXT, db.episodesFor(p.id).filter { !it.played }.reversed().map { it.id })
                changedQueue(); toast("Added")
            },
            "Mark all played" to { db.markAllPlayed(p.id); render() },
            "Similar shows" to { similar(p) },
            "Unfollow" to { confirm("Unfollow ${p.title}?") {
                db.removePodcast(p.id); discoverCache = null; show(Screen.Shows, push = false)
            } },
        ))
    }

    private fun similar(p: Podcast) {
        searchText = ""
        episodeResults = null
        searchResults = null
        show(Screen.Search)
        setRows(listOf(Row("Finding shows like ${p.title}…", dim = true)))
        val cc = db.setting("country")
        val followed = db.podcasts()
        bg {
            var pod = p
            if (pod.genres.isEmpty() && pod.itunesId.isNotEmpty()) {
                Directory.lookup(listOf(pod.itunesId), cc).firstOrNull()?.let { pod = pod.copy(genres = it.genres) }
            }
            val res = if (pod.genres.isEmpty()) Directory.search(pod.author.ifEmpty { pod.title }, cc)
            else Directory.suggestions(listOf(pod), cc, charts)
            val mine = followed.map { it.feedUrl }.toSet()
            onUi { searchResults = res.filter { it.feedUrl !in mine }; if (screen is Screen.Search) renderSearch() }
        }
    }

    private fun dirDialog(d: DirItem) {
        val following = db.podcastByFeed(d.feedUrl)
        val b = AlertDialog.Builder(this).setTitle(d.title)
            .setMessage(listOf(d.author, d.genre, if (d.episodes > 0) "${d.episodes} episodes" else "", d.why)
                .filter { it.isNotEmpty() }.joinToString("\n"))
        if (following != null) b.setPositiveButton("Open") { _, _ -> show(Screen.Show(following.id)) }
        else b.setPositiveButton("Follow") { _, _ -> follow(d) }
        b.setNegativeButton("Close", null).show()
    }

    private fun follow(d: DirItem) {
        val id = db.addPodcast(d.feedUrl, d.title, d.author, d.itunesId, d.genres)
        AppLog.i("follow ${d.title} ${d.feedUrl}")
        toast("Following ${d.title.ifEmpty { "feed" }}")
        refreshFeeds(false, listOf(id))
        rerenderDir()
    }

    /** Redraw the current list keeping scroll, without refetching (updates +/✓). */
    private fun rerenderDir() {
        when (screen) {
            Screen.Charts -> charts.cached(db.setting("country"), chartGenre)?.let { setRows(dirRows(it.first, false)) }
            Screen.Discover -> discoverCache?.let { setRows(dirRows(it, true)) }
            Screen.Search -> searchResults?.let { setRows(dirRows(it, false)) } ?: render()
            Screen.Radio -> radioList?.let { setRows(stationRows(it)) }
            else -> render()
        }
    }

    private fun addFeedUrl() = askText("Add feed by URL", hintText = "https://…") { url ->
        if (url.startsWith("http")) follow(DirItem("", "", "", url, "", "", 0)) else toast("Not a URL")
    }

    private fun pickSpeed() {
        val speeds = listOf("0.8", "0.9", "1.0", "1.1", "1.2", "1.3", "1.5", "1.7", "2.0", "2.5", "3.0")
        AlertDialog.Builder(this).setTitle("Speed").setItems(speeds.map { it + "x" }.toTypedArray()) { _, i ->
            withService { it.setSpeed(speeds[i].toFloat()) }
            speedBtn.text = speeds[i] + "x"
        }.show()
    }

    private fun menu() {
        val auto = db.setting("autoplay") == "1"
        val rem = db.setting("remove_played_from_up_next") == "1"
        val pm = getSystemService(PowerManager::class.java)
        val battOk = pm.isIgnoringBatteryOptimizations(packageName)
        menuDialog("PodLite ${BuildConfigLite.version(this)}", listOf(
            "Sleep timer: ${PlaybackService.instance?.sleepLabel() ?: "off"}" to { sleepMenu() },
            "Refresh all feeds" to { refreshFeeds(false) },
            "Add feed by URL" to { addFeedUrl() },
            "Auto-play next: ${if (auto) "ON" else "OFF"}" to {
                db.setSetting("autoplay", if (auto) "0" else "1"); PlaybackService.instance?.refreshNext()
            },
            "Remove finished from Up Next: ${if (rem) "ON" else "OFF"}" to { db.setSetting("remove_played_from_up_next", if (rem) "0" else "1") },
            "Skip back: ${db.setting("skip_back")}s" to { askText("Skip back seconds", db.setting("skip_back")) {
                it.toIntOrNull()?.let { v -> db.setSetting("skip_back", v.toString()); toast("Applies after restart") } } },
            "Skip forward: ${db.setting("skip_forward")}s" to { askText("Skip forward seconds", db.setting("skip_forward")) {
                it.toIntOrNull()?.let { v -> db.setSetting("skip_forward", v.toString()); toast("Applies after restart") } } },
            "Store country: ${db.setting("country")}" to { askText("Country code (us, gb, ca…)", db.setting("country")) {
                db.setSetting("country", it.lowercase().take(2)); discoverCache = null } },
            "Auto-resume after headphones drop or another app's audio: ${if (db.setting("auto_resume") != "0") "ON" else "OFF"}" to {
                db.setSetting("auto_resume", if (db.setting("auto_resume") != "0") "0" else "1")
            },
            "Background playback: ${if (battOk) "unrestricted ✓" else "RESTRICTED — tap to fix"}" to { askBattery(force = true) },
            "Night Owl mode: ${if (nightOwl) "ON" else "OFF"}" to { db.setSetting("night_owl", if (nightOwl) "0" else "1"); recreate() },
            "Night Owl schedule: ${owlSchedLabel()}" to { owlScheduleMenu() },
            "Accent color…" to { pickAccent() },
            "Save for offline: ${dlLabel()}" to { pickDownloadAhead() },
            "Offline saving on mobile data: ${if (db.setting("download_wifi_only") != "0") "OFF (Wi-Fi only)" else "ON"}" to {
                db.setSetting("download_wifi_only", if (db.setting("download_wifi_only") != "0") "0" else "1")
                Downloads.sync(this, PlaybackService.instance?.currentId)
            },
            "Visualizer: ${if (db.setting("viz") == "1") "ON" else "OFF"}" to {
                val on = db.setting("viz") != "1"
                db.setSetting("viz", if (on) "1" else "0")
                Viz.active = on
                vizView.visibility = if (on) View.VISIBLE else View.GONE
            },
            "Video: ${if (db.setting("video") != "0") "ON" else "OFF (audio only)"}" to {
                db.setSetting("video", if (db.setting("video") != "0") "0" else "1"); applyVideo()
            },
            "Auto picture-in-picture: ${if (db.setting("pip_auto") != "0") "ON" else "OFF"}" to {
                db.setSetting("pip_auto", if (db.setting("pip_auto") != "0") "0" else "1")
            },
            "Check for updates (build ${Updater.currentBuild(this)})" to { checkUpdate(manual = true) },
            "Export backup (for PC/phone)…" to { exportBackup() },
            "Import backup…" to { importBackup() },
            "Bug report…" to { bugReport() },
        ))
    }

    // ================= sleep timer =================
    private fun sleepMenu() {
        val s = PlaybackService.instance ?: run { toast("Play something first"); return }
        val mins = listOf(15, 30, 45, 60, 90, 120)
        menuDialog("Sleep timer (now: ${s.sleepLabel()})",
            listOf<Pair<String, () -> Any?>>("Off" to { s.setSleepTimer(null) }) +
            mins.map { m -> (if (m < 60) "$m minutes" else if (m == 60) "1 hour" else "${m / 60.0} hours".replace(".0 ", " ")) to
                    { s.setSleepTimer(m * 60_000L); toast("Pausing in $m min, with a fade") } } +
            listOf<Pair<String, () -> Any?>>(
                "End of this episode" to { s.setSleepTimer(null, endOfEpisode = true); toast("Pausing when this episode ends") },
                "At a time…" to {
                    askText("Pause at (e.g. 1:00 or 23:30)") { t ->
                        val m = NightOwlSchedule.parse(t)
                        if (m == null) toast("Use a time like 1:00 or 23:30") else {
                            val now = Calendar.getInstance()
                            val nowMin = now.get(Calendar.HOUR_OF_DAY) * 60 + now.get(Calendar.MINUTE)
                            val diff = ((m - nowMin) % 1440 + 1440) % 1440
                            val ms = (if (diff == 0) 1440 else diff) * 60_000L - now.get(Calendar.SECOND) * 1000L
                            s.setSleepTimer(ms)
                            toast("Pausing at ${NightOwlSchedule.fmt(m)}")
                        }
                    }
                },
            ))
    }

    // ================= backup =================
    private val REQ_EXPORT = 41
    private val REQ_IMPORT = 42

    private fun exportBackup() {
        @Suppress("DEPRECATION")
        startActivityForResult(Intent(Intent.ACTION_CREATE_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE)
            .setType("application/json").putExtra(Intent.EXTRA_TITLE, "podlite-backup.json"), REQ_EXPORT)
    }

    private fun importBackup() {
        @Suppress("DEPRECATION")
        startActivityForResult(Intent(Intent.ACTION_OPEN_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE)
            .setType("*/*"), REQ_IMPORT)
    }

    @Deprecated("Deprecated in Java")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        @Suppress("DEPRECATION")
        super.onActivityResult(requestCode, resultCode, data)
        val uri = data?.data ?: return
        if (resultCode != RESULT_OK) return
        if (requestCode == REQ_EXPORT) bg {
            val json = Backup.export(db)
            contentResolver.openOutputStream(uri, "wt")?.use { it.write(json.toByteArray()) }
            onUi { toast("Backup saved") }
        } else if (requestCode == REQ_IMPORT) bg {
            val text = contentResolver.openInputStream(uri)?.use { String(it.readBytes(), Charsets.UTF_8) } ?: ""
            val r = Backup.import(db, text)
            AppLog.i("imported backup: ${r.newPodcasts.size} shows, ${r.episodes} episodes, ${r.playlists} playlists")
            onUi {
                toast("Imported ${r.newPodcasts.size} new shows, ${r.playlists} playlists, ${r.radio} stations")
                refreshFeeds(false, r.newPodcasts)
                PlaybackService.instance?.refreshNext()
                recreate()   // applies imported accent / Night Owl / visualizer settings
            }
        }
    }

    private fun owlSchedLabel(): String {
        if (db.setting("night_owl_auto") != "1") return "OFF"
        val f = NightOwlSchedule.parse(db.setting("night_owl_from"))
        val t = NightOwlSchedule.parse(db.setting("night_owl_to"))
        return if (f == null || t == null) "OFF" else "${NightOwlSchedule.fmt(f)}–${NightOwlSchedule.fmt(t)}"
    }

    private fun owlScheduleMenu() {
        val on = db.setting("night_owl_auto") == "1"
        val hours = "${db.setting("night_owl_from")}-${db.setting("night_owl_to")}"
        menuDialog("Night Owl schedule", listOf(
            (if (on) "Turn schedule off" else "Turn schedule on ($hours)") to {
                db.setSetting("night_owl_auto", if (on) "0" else "1")
                db.setSetting("night_owl_sched_state", "")
                if (!on && NightOwlSchedule.apply(db)) recreate() else toast(if (on) "Schedule off" else "Schedule on: $hours")
            },
            "Change hours ($hours)…" to {
                askText("Night Owl hours, start-end", hours, "22:00-07:00") { txt ->
                    val parts = txt.split('-', '–', '—').map { it.trim() }
                    val f = parts.getOrNull(0)?.let { NightOwlSchedule.parse(it) }
                    val t = parts.getOrNull(1)?.let { NightOwlSchedule.parse(it) }
                    if (parts.size != 2 || f == null || t == null || f == t) { toast("Use start-end, like 22:00-07:00"); return@askText }
                    db.setSetting("night_owl_from", NightOwlSchedule.fmt(f))
                    db.setSetting("night_owl_to", NightOwlSchedule.fmt(t))
                    db.setSetting("night_owl_auto", "1")
                    db.setSetting("night_owl_sched_state", "")
                    if (NightOwlSchedule.apply(db)) recreate()
                    else toast("Night Owl ${NightOwlSchedule.fmt(f)}–${NightOwlSchedule.fmt(t)}")
                }
            },
        ))
    }

    private fun dlLabel(): String = when (val n = db.setting("download_ahead").toIntOrNull() ?: 2) {
        0 -> "OFF"; 1 -> "playing + next episode"; else -> "playing + next $n"
    }

    private fun pickDownloadAhead() {
        val opts = listOf(0, 1, 2, 3, 5)
        val names = opts.map { if (it == 0) "Off (always stream)" else "Playing episode + next $it in Up Next" }
        AlertDialog.Builder(this).setTitle("Save for offline").setItems(names.toTypedArray()) { _, i ->
            db.setSetting("download_ahead", opts[i].toString())
            Downloads.sync(this, PlaybackService.instance?.currentId)
            render()
        }.show()
    }

    private fun pickAccent() {
        val names = ACCENTS.map { it.first } + "Custom (hex)…"
        AlertDialog.Builder(this).setTitle("Accent color").setItems(names.toTypedArray()) { _, i ->
            if (i < ACCENTS.size) setAccent(ACCENTS[i].second)
            else askText("Hex color", db.setting("accent"), "#39FF14") { setAccent(it) }
        }.show()
    }

    private fun setAccent(hex: String) {
        val h = if (hex.startsWith("#")) hex else "#$hex"
        try { Color.parseColor(h) } catch (e: Exception) { toast("Not a color"); return }
        db.setSetting("accent", h.uppercase())
        if (nightOwl) toast("Applies when Night Owl mode is off")
        WidgetUi.push(this)
        recreate()
    }

    private fun askBattery(force: Boolean) {
        val pm = getSystemService(PowerManager::class.java)
        if (pm.isIgnoringBatteryOptimizations(packageName)) {
            if (force) toast("Already unrestricted")
            return
        }
        // Ask again every 3 days until it's allowed: a restricted app gets frozen at night.
        val last = db.setting("asked_battery").toLongOrNull() ?: 0L // older builds stored "1"
        if (!force && System.currentTimeMillis() - last < 3 * 24 * 3600_000L) return
        db.setSetting("asked_battery", System.currentTimeMillis().toString())
        AlertDialog.Builder(this).setTitle("Play all night")
            .setMessage("To keep playing for hours with the screen off, allow PodLite to run without battery restrictions. " +
                    "Some phones (Samsung, Xiaomi…) also need it set to “Unrestricted” in the app's battery settings.")
            .setPositiveButton("Allow") { _, _ ->
                try {
                    startActivity(Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS, Uri.parse("package:$packageName")))
                } catch (e: Exception) {
                    startActivity(Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS))
                }
            }.setNegativeButton("Later", null).show()
    }

    /**
     * Bug report: builds a plain-text summary of the recent logs and shows it with Copy (paste it to
     * Claude) and Share zip (the full logs). The note is optional.
     */
    private fun bugReport() {
        toast("Reading the logs…")
        bg {
            AppLog.i("bug report opened | ${AppLog.deviceState(this)}")
            val text = AppLog.summary(this)
            onUi { showReport(text) }
        }
    }

    private fun showReport(text: String) {
        val note = EditText(this).apply {
            hint = "What happened? (optional, e.g. stopped around 2am)"
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_MULTI_LINE or
                    InputType.TYPE_TEXT_FLAG_CAP_SENTENCES
            maxLines = 3
        }
        val body = TextView(this).apply {
            this.text = text; setTextIsSelectable(true); textSize = 11f; typeface = Typeface.MONOSPACE
            setPadding(0, dp(8), 0, dp(8))
        }
        val box = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(20), dp(8), dp(20), 0)
            addView(note)
            addView(ScrollView(this@MainActivity).apply { addView(body) },
                LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT,
                    (resources.displayMetrics.heightPixels * 0.5).toInt()))
        }
        fun withNote(): Pair<String, String> {
            val n = note.text.toString().trim()
            val t = if (n.isEmpty()) text
                else text.replaceFirst("What happened (user): (not given)", "What happened (user): $n")
            return n to t
        }
        AlertDialog.Builder(this).setTitle("Bug report").setView(box)
            .setPositiveButton("Copy") { _, _ ->
                val (n, t) = withNote()
                AppLog.i("bug report copied: $n")
                val cm = getSystemService(ClipboardManager::class.java)
                cm.setPrimaryClip(ClipData.newPlainText("PodLite bug report", t))
                toast("Copied. Paste it into your chat with Claude.")
            }
            .setNeutralButton("Share zip") { _, _ -> val (n, t) = withNote(); sendReport(n, t) }
            .setNegativeButton("Close", null).show()
    }

    private fun sendReport(note: String, summaryText: String) {
        bg {
            val f = AppLog.makeReport(this, note, summaryText)
            onUi {
                val uri = FileProvider.getUriForFile(this, "app.podlite.files", f)
                val send = Intent(Intent.ACTION_SEND).apply {
                    type = "application/zip"
                    putExtra(Intent.EXTRA_STREAM, uri)
                    putExtra(Intent.EXTRA_SUBJECT, "PodLite bug report")
                    putExtra(Intent.EXTRA_TEXT, summaryText.take(50_000))
                    addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
                }
                startActivity(Intent.createChooser(send, "Send bug report"))
            }
        }
    }

    private fun showNowPlayingNotes() {
        val id = PlaybackService.instance?.currentId ?: return
        val e = db.episode(id) ?: return
        textDialog(e.title, "${e.podcastTitle} · ${fmtDate(e.pubTs)}\n\n${e.description}")
    }

    // ================= playback =================
    private fun play(id: Long, context: Long?) {
        withService { s -> s.playEpisode(id, context); render() }
        askBattery(force = false)
    }

    private fun togglePlay() {
        val c = controller ?: return
        if (c.mediaItemCount == 0) {
            db.nextInPlaylist(Db.UP_NEXT, null)?.let { play(it, null) } ?: toast("Pick an episode")
            return
        }
        if (c.playbackState == androidx.media3.common.Player.STATE_IDLE || c.playbackState == androidx.media3.common.Player.STATE_ENDED) {
            c.prepare()
        }
        if (c.isPlaying || c.playWhenReady) c.pause() else c.play()
    }

    private fun changedQueue() {
        PlaybackService.instance?.refreshNext()
        render()
    }

    private var lastShownId: Long? = null
    private val updater = object : Runnable {
        override fun run() {
            val c = controller
            if (c != null && !seeking) {
                val d = c.duration
                val p = c.currentPosition
                seek.progress = if (d != C.TIME_UNSET && d > 0) (p * 1000 / d).toInt() else 0
                timeText.text = "${fmtTime(p / 1000)} / ${if (d != C.TIME_UNSET) fmtTime(d / 1000) else "--"}"
                playBtn.text = if (c.playWhenReady) "❚❚" else "▶"
                val md = c.mediaMetadata
                nowText.text = if (c.mediaItemCount == 0) "Nothing playing" else "${md.artist ?: ""} — ${md.title ?: ""}" +
                        if (c.playbackState == androidx.media3.common.Player.STATE_BUFFERING && c.playWhenReady) "  (buffering…)" else ""
                val v = c.currentTracks.isTypeSelected(C.TRACK_TYPE_VIDEO) && c.videoSize.width > 0
                if (v != hasVideo) {
                    hasVideo = v
                    if (!v) videoBig = false
                    pipBtn.visibility = if (v && Build.VERSION.SDK_INT >= 26) View.VISIBLE else View.GONE
                    layoutVideo()
                }
                val id = PlaybackService.instance?.currentId
                if (id != lastShownId) {
                    lastShownId = id
                    if (screen !is Screen.Charts && screen !is Screen.Discover && screen !is Screen.Search && screen !is Screen.Radio) render()
                }
            }
            ui.postDelayed(this, 500)
        }
    }

    // ================= feeds =================
    private fun refreshFeeds(staleOnly: Boolean, ids: List<Long>? = null) {
        val pods = ids?.mapNotNull { db.podcast(it) } ?: db.podcasts()
        val now = System.currentTimeMillis()
        val todo = pods.filter { !staleOnly || now - it.lastRefresh > 3600_000 }
        if (todo.isEmpty()) return
        refreshing += todo.size
        if (screen is Screen.New) render()
        for (p in todo) {
            App.bg.execute {
                var newCount = 0
                try {
                    val res = Feeds.download(p.feedUrl, p.etag, p.lastModified)
                    if (res == null) db.touchRefresh(p.id)
                    else if (db.podcast(p.id) != null) newCount = db.storeFeed(p.id, res.first, res.second, res.third)
                    if (newCount > 0) AppLog.i("feed ${p.feedUrl}: $newCount new")
                } catch (e: Exception) {
                    AppLog.w("feed failed ${p.feedUrl}: $e")
                    onUi { toast("Couldn't update ${p.title.ifEmpty { p.feedUrl }.take(40)}") }
                }
                onUi {
                    refreshing = (refreshing - 1).coerceAtLeast(0)
                    if (screen !is Screen.Charts && screen !is Screen.Discover && screen !is Screen.Search && screen !is Screen.Radio) render()
                }
            }
        }
    }
}
