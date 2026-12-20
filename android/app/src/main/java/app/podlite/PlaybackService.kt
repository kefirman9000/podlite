package app.podlite

import android.app.ActivityManager
import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Intent
import android.content.IntentFilter
import android.media.AudioDeviceCallback
import android.media.AudioDeviceInfo
import android.media.AudioManager
import android.net.ConnectivityManager
import android.net.Network
import android.net.Uri
import android.os.PowerManager
import android.os.SystemClock
import android.os.Handler
import android.os.Looper
import androidx.annotation.OptIn
import androidx.media3.common.AudioAttributes
import androidx.media3.common.C
import androidx.media3.common.ForwardingPlayer
import androidx.media3.common.MediaItem
import androidx.media3.common.MediaMetadata
import androidx.media3.common.PlaybackException
import androidx.media3.common.Player
import androidx.media3.common.util.UnstableApi
import androidx.media3.datasource.DefaultDataSource
import androidx.media3.datasource.DefaultHttpDataSource
import android.content.Context
import androidx.media3.exoplayer.DefaultLoadControl
import androidx.media3.exoplayer.DefaultRenderersFactory
import androidx.media3.exoplayer.audio.AudioSink
import androidx.media3.exoplayer.audio.DefaultAudioSink
import androidx.media3.exoplayer.audio.TeeAudioProcessor
import androidx.media3.exoplayer.ExoPlayer
import androidx.media3.exoplayer.source.DefaultMediaSourceFactory
import androidx.media3.exoplayer.upstream.DefaultLoadErrorHandlingPolicy
import androidx.media3.exoplayer.upstream.LoadErrorHandlingPolicy
import androidx.media3.session.MediaSession
import androidx.media3.session.MediaSessionService

/**
 * Owns the player and the "what plays next" rules, so playback keeps going with the UI closed.
 * Runs as a foreground media service (notification) with a network wake lock + Wi-Fi lock.
 * The player queue always holds [current, next] so transitions are seamless even in deep sleep.
 */
@OptIn(UnstableApi::class)
class PlaybackService : MediaSessionService(), Player.Listener {

    companion object {
        @Volatile var instance: PlaybackService? = null
            private set
        private val HEADPHONES = setOf(AudioDeviceInfo.TYPE_BLUETOOTH_A2DP, AudioDeviceInfo.TYPE_WIRED_HEADPHONES,
            AudioDeviceInfo.TYPE_WIRED_HEADSET, AudioDeviceInfo.TYPE_USB_HEADSET, 26 /* TYPE_BLE_HEADSET */,
            27 /* TYPE_BLE_SPEAKER */)
    }

    lateinit var player: ExoPlayer
        private set
    private lateinit var session: MediaSession
    private lateinit var db: Db
    private val handler = Handler(Looper.getMainLooper())

    var currentId: Long? = null
        private set
    /** Playlist that auto-play walks through; null = Up Next. */
    var contextPlaylist: Long? = null
        private set
    private var errorRetries = 0
    private var lastGoodPos = 0L
    private var beats = 0
    /** When the current run of player errors began (elapsedRealtime), 0 = none. Retries are budgeted by time. */
    private var errorStreakStart = 0L
    private var lastPrepareAt = 0L
    /** Keeps the CPU awake while a retry is waiting, so a sleeping phone doesn't skip it. */
    private lateinit var retryLock: PowerManager.WakeLock
    /** Episode queued after the current one, so offline cleanup never deletes its saved file. */
    @Volatile var queuedNextId: Long? = null
        private set

    // Auto-resume after an interruption: why and when playback was paused for us (not by the user).
    private var pausedBy = ""          // "noisy" (headphones/Bluetooth dropped) or "focus" (another app/alarm)
    private var pausedAt = 0L          // elapsedRealtime
    private var quietChecks = 0
    private val RESUME_WINDOW_MS = 10 * 60_000L
    private lateinit var audio: AudioManager
    private var netCallback: ConnectivityManager.NetworkCallback? = null

    private val deviceCallback = object : AudioDeviceCallback() {
        override fun onAudioDevicesAdded(added: Array<out AudioDeviceInfo>) {
            val heads = added.filter { it.isSink && it.type in HEADPHONES }
            if (heads.isEmpty()) return
            AppLog.i("audio output connected: ${heads.joinToString { "${it.productName} (type ${it.type})" }}")
            if (pausedBy == "noisy" && canAutoResume()) {
                // Give the Bluetooth link a moment to settle before audio goes to it.
                handler.postDelayed({ if (pausedBy == "noisy" && canAutoResume()) autoResume("headphones reconnected") }, 2500)
            }
        }
        override fun onAudioDevicesRemoved(removed: Array<out AudioDeviceInfo>) {
            val heads = removed.filter { it.isSink && it.type in HEADPHONES }
            if (heads.isNotEmpty()) AppLog.i("audio output disconnected: ${heads.joinToString { "${it.productName} (type ${it.type})" }}")
        }
    }

    private val systemEvents = object : BroadcastReceiver() {
        override fun onReceive(c: android.content.Context, i: Intent) {
            val pm = getSystemService(PowerManager::class.java)
            when (i.action) {
                PowerManager.ACTION_DEVICE_IDLE_MODE_CHANGED -> AppLog.i("Doze ${if (pm.isDeviceIdleMode) "on" else "off"}")
                PowerManager.ACTION_POWER_SAVE_MODE_CHANGED -> AppLog.i("battery saver ${if (pm.isPowerSaveMode) "on" else "off"}")
                Intent.ACTION_SCREEN_OFF -> AppLog.i("screen off")
                Intent.ACTION_SCREEN_ON -> AppLog.i("screen on")
            }
        }
    }

    /** Keep retrying flaky network loads for a long time instead of failing (stays in "buffering"). */
    private class PatientRetry : DefaultLoadErrorHandlingPolicy() {
        override fun getRetryDelayMsFor(info: LoadErrorHandlingPolicy.LoadErrorInfo): Long {
            val d = super.getRetryDelayMsFor(info)
            if (d == C.TIME_UNSET) return d
            AppLog.w("load error #${info.errorCount}: ${info.exception}")
            return minOf(info.errorCount * 2000L, 30_000L)
        }
        override fun getMinimumLoadableRetryCount(dataType: Int) = 40
    }

    override fun onCreate() {
        super.onCreate()
        db = Db.get(this)
        audio = getSystemService(AudioManager::class.java)
        retryLock = getSystemService(PowerManager::class.java)
            .newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "PodLite:retry").apply { setReferenceCounted(false) }
        val http = DefaultHttpDataSource.Factory()
            .setUserAgent(Net.UA)
            .setAllowCrossProtocolRedirects(true) // podcast trackers often bounce http <-> https
            .setConnectTimeoutMs(30_000)
            .setReadTimeoutMs(30_000)
        val sources = DefaultMediaSourceFactory(DefaultDataSource.Factory(this, http))
            .setLoadErrorHandlingPolicy(PatientRetry())
        val load = DefaultLoadControl.Builder()
            .setBufferDurationsMs(60_000, 240_000, 2_500, 5_000) // big buffer rides out network blips
            .build()
        // Taps decoded audio for the visualizer; Viz ignores it unless the visualizer is on screen.
        val renderers = object : DefaultRenderersFactory(this) {
            override fun buildAudioSink(context: Context, enableFloatOutput: Boolean,
                                        enableAudioTrackPlaybackParams: Boolean): AudioSink =
                DefaultAudioSink.Builder(context).setAudioProcessors(arrayOf(TeeAudioProcessor(Viz))).build()
        }
        player = ExoPlayer.Builder(this, renderers)
            .setMediaSourceFactory(sources)
            .setLoadControl(load)
            .setAudioAttributes(AudioAttributes.Builder().setUsage(C.USAGE_MEDIA)
                .setContentType(C.AUDIO_CONTENT_TYPE_SPEECH).build(), true)
            .setHandleAudioBecomingNoisy(true)
            .setWakeMode(C.WAKE_MODE_NETWORK)
            .setSeekBackIncrementMs((db.setting("skip_back").toLongOrNull() ?: 15) * 1000)
            .setSeekForwardIncrementMs((db.setting("skip_forward").toLongOrNull() ?: 30) * 1000)
            .build()
        player.addListener(this)
        // Video decoding stays off unless the app is on screen (or in picture-in-picture) — saves battery.
        player.trackSelectionParameters = player.trackSelectionParameters.buildUpon()
            .setTrackTypeDisabled(C.TRACK_TYPE_VIDEO, true).build()
        val open = PendingIntent.getActivity(this, 0, Intent(this, MainActivity::class.java),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
        // Notification / headset / Bluetooth "next" goes through skipToNext() too, and stays enabled
        // even when nothing is pre-queued (e.g. auto-play off, or Up Next empty).
        val sessionPlayer = object : ForwardingPlayer(player) {
            override fun getAvailableCommands(): Player.Commands = super.getAvailableCommands().buildUpon()
                .add(Player.COMMAND_SEEK_TO_NEXT).add(Player.COMMAND_SEEK_TO_NEXT_MEDIA_ITEM)
                .add(Player.COMMAND_SEEK_TO_PREVIOUS).add(Player.COMMAND_SEEK_TO_PREVIOUS_MEDIA_ITEM).build()
            override fun isCommandAvailable(command: Int) =
                command == Player.COMMAND_SEEK_TO_NEXT || command == Player.COMMAND_SEEK_TO_NEXT_MEDIA_ITEM ||
                    command == Player.COMMAND_SEEK_TO_PREVIOUS || command == Player.COMMAND_SEEK_TO_PREVIOUS_MEDIA_ITEM ||
                    super.isCommandAvailable(command)
            override fun seekToNext() = skipToNext()
            override fun seekToNextMediaItem() = skipToNext()
            override fun seekToPrevious() = skipToPrevious()
            override fun seekToPreviousMediaItem() = skipToPrevious()
        }
        session = MediaSession.Builder(this, sessionPlayer).setSessionActivity(open).build()
        instance = this
        AppLog.i("service created | ${AppLog.deviceState(this)}")
        restoreLast()
        handler.postDelayed(tick, 10_000)
        WidgetUi.push(this)
        watchSystem()
    }

    /** Extra log lines for bug reports: deep sleep, battery saver, screen, network, headphones. */
    private fun watchSystem() {
        try {
            val f = IntentFilter().apply {
                addAction(PowerManager.ACTION_DEVICE_IDLE_MODE_CHANGED)
                addAction(PowerManager.ACTION_POWER_SAVE_MODE_CHANGED)
                addAction(Intent.ACTION_SCREEN_OFF)
                addAction(Intent.ACTION_SCREEN_ON)
            }
            androidx.core.content.ContextCompat.registerReceiver(this, systemEvents, f,
                androidx.core.content.ContextCompat.RECEIVER_NOT_EXPORTED)
            audio.registerAudioDeviceCallback(deviceCallback, handler)
            val cb = object : ConnectivityManager.NetworkCallback() {
                override fun onAvailable(network: Network) { AppLog.i("network available") }
                override fun onLost(network: Network) { AppLog.w("network lost") }
            }
            getSystemService(ConnectivityManager::class.java).registerDefaultNetworkCallback(cb)
            netCallback = cb
        } catch (e: Exception) {
            AppLog.w("system watch failed: $e")
        }
    }

    override fun onTrimMemory(level: Int) {
        super.onTrimMemory(level)
        AppLog.w("low memory warning (trim level $level)")
    }

    /** Is this service running as a foreground service right now? (Android can kill it otherwise.) */
    private fun inForeground(): Boolean? = try {
        @Suppress("DEPRECATION")
        getSystemService(ActivityManager::class.java).getRunningServices(50)
            .firstOrNull { it.service.className == PlaybackService::class.java.name }?.foreground
    } catch (e: Exception) { null }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            WidgetUi.ACTION_NEXT -> { skipToNext(); return START_NOT_STICKY }
            WidgetUi.ACTION_PREV -> { skipToPrevious(); return START_NOT_STICKY }
            WidgetUi.ACTION_BACK -> { if (player.mediaItemCount > 0) player.seekBack(); return START_NOT_STICKY }
        }
        return super.onStartCommand(intent, flags, startId)
    }

    // ================= radio =================
    var station: Station? = null
        private set

    fun playStation(st: Station) {
        savePosition()
        currentId = null
        contextPlaylist = null
        station = st
        val item = MediaItem.Builder().setMediaId("radio:" + st.uuid).setUri(st.url)
            .setMediaMetadata(MediaMetadata.Builder().setTitle(st.name)
                .setArtist("Radio" + if (st.tags.isNotEmpty()) " · " + st.tags else "").build()).build()
        player.setMediaItems(listOf(item), 0, 0L)
        player.setPlaybackSpeed(1f)
        player.prepare()
        player.play()
        errorRetries = 0
        errorStreakStart = 0
        lastPrepareAt = SystemClock.elapsedRealtime()
        clearAutoResume()
        AppLog.i("radio '${st.name}' ${st.url}")
    }

    override fun onGetSession(controllerInfo: MediaSession.ControllerInfo): MediaSession = session

    override fun onTaskRemoved(rootIntent: Intent?) {
        AppLog.i("task removed (app swiped away); playing=${player.playWhenReady}")
        if (!player.playWhenReady || player.mediaItemCount == 0) {
            savePosition()
            stopSelf()
        }
    }

    override fun onDestroy() {
        AppLog.i("service destroyed at pos=${player.currentPosition / 1000}s")
        handler.removeCallbacksAndMessages(null)
        if (retryLock.isHeld) retryLock.release()
        try {
            unregisterReceiver(systemEvents)
            audio.unregisterAudioDeviceCallback(deviceCallback)
            netCallback?.let { getSystemService(ConnectivityManager::class.java).unregisterNetworkCallback(it) }
        } catch (_: Exception) {}
        savePosition()
        instance = null
        session.release()
        player.release()
        super.onDestroy()
    }

    // ================= commands (main thread) =================
    fun playEpisode(id: Long, context: Long?, record: Boolean = true) {
        if (record) currentId?.takeIf { it != id }?.let { pushHistory(it, positionOf(it)) }
        savePosition()
        val ep = db.episode(id) ?: return
        if (ep.played) db.setPlayed(id, false)
        currentId = id
        contextPlaylist = context
        val start = if (!ep.played && ep.positionMs > 5000) ep.positionMs - 3000 else 0L
        val items = mutableListOf(item(ep))
        val next = nextId(id)
        queuedNextId = next
        next?.let { n -> db.episode(n)?.let { items += item(it) } }
        player.setMediaItems(items, 0, start)
        player.setPlaybackSpeed(db.setting("speed").toFloatOrNull() ?: 1f)
        player.prepare()
        player.play()
        station = null
        errorRetries = 0
        errorStreakStart = 0
        lastPrepareAt = SystemClock.elapsedRealtime()
        clearAutoResume()
        lastGoodPos = start
        remember()
        Downloads.sync(this, id)
        AppLog.i("play #$id '${ep.title}' / '${ep.podcastTitle}' from ${start / 1000}s ctx=$context url=${ep.audioUrl}")
    }

    /**
     * The Next button: always loads and plays the next episode, whatever state the player is in
     * (paused, stopped, restored after a restart) and whether or not auto-play is on.
     * Order: the playlist being played -> Up Next -> the next unplayed episode of the same show.
     */
    fun skipToNext() {
        if (station != null && currentId == null) { nextStation(); return }
        val cur = currentId
        if (cur == null) {
            db.nextInPlaylist(Db.UP_NEXT, null)?.let { playEpisode(it, null) }
            return
        }
        val pick = manualNext(cur) // decide before finished() removes cur from Up Next
        AppLog.i("next pressed on #$cur -> ${pick?.first ?: "nothing"}")
        pushHistory(cur, positionOf(cur))
        finished(cur)
        currentId = null // so playEpisode doesn't write a resume point back onto the skipped episode
        if (pick != null) {
            playEpisode(pick.first, pick.second)
        } else {
            player.stop(); player.clearMediaItems(); remember()
            Downloads.sync(this, null)
            WidgetUi.push(this)
        }
    }

    /**
     * The Back button: goes to the episode you were listening to before this one, at the spot you left it,
     * and puts the current episode at the front of Up Next so Next brings you straight back.
     * With no earlier episode, it restarts the current one. On radio: the previous favorite station.
     */
    fun skipToPrevious() {
        if (station != null && currentId == null) { nextStation(-1); return }
        val cur = currentId
        var pick: Pair<Long, Long>? = null
        val hist = history()
        while (hist.isNotEmpty()) {
            val h = hist.removeAt(hist.size - 1)
            if (h.first != cur && db.episode(h.first) != null) { pick = h; break }
        }
        saveHistory(hist)
        if (pick == null) {
            if (cur != null) { player.seekTo(0); player.play() }
            return
        }
        AppLog.i("back pressed on #$cur -> #${pick.first} at ${pick.second / 1000}s")
        if (cur != null) {
            savePosition()
            db.addToPlaylist(Db.UP_NEXT, listOf(cur), front = true)
        }
        db.setPlayed(pick.first, false)
        if (pick.second > 0) db.savePosition(pick.first, pick.second, 0)
        currentId = null
        playEpisode(pick.first, null, record = false)
    }

    // History of episodes left behind (newest last), "id@ms,id@ms", kept to the last 30.
    private fun history(): MutableList<Pair<Long, Long>> = db.setting("history").split(',').mapNotNull { e ->
        val p = e.split('@'); val id = p[0].toLongOrNull() ?: return@mapNotNull null
        id to (p.getOrNull(1)?.toLongOrNull() ?: 0L)
    }.toMutableList()

    private fun saveHistory(h: List<Pair<Long, Long>>) =
        db.setSetting("history", h.takeLast(30).joinToString(",") { "${it.first}@${it.second}" })

    private fun pushHistory(id: Long, posMs: Long) {
        val h = history().apply { removeAll { it.first == id }; add(id to posMs) }
        saveHistory(h)
    }

    /** Where the player is in episode [id] (0 if it isn't the loaded one, or it's basically finished). */
    private fun positionOf(id: Long): Long {
        if (player.currentMediaItem?.mediaId != id.toString()) return 0L
        val pos = player.currentPosition
        val dur = player.duration.takeIf { it != C.TIME_UNSET } ?: 0L
        return if (dur > 0 && pos > dur * 0.95) 0L else pos
    }

    /** Radio "next": the favorite after the one playing (alphabetical, wraps around). */
    private fun nextStation(step: Int = 1) {
        val cur = station ?: return
        val favs = db.radioFavs()
        if (favs.isEmpty()) return
        val i = favs.indexOfFirst { it.uuid == cur.uuid }
        val n = if (i < 0) favs[if (step > 0) 0 else favs.size - 1] else favs[((i + step) % favs.size + favs.size) % favs.size]
        if (n.uuid == cur.uuid) return
        AppLog.i("next station: '${cur.name}' -> '${n.name}'")
        playStation(n)
        WidgetUi.push(this)
    }

    /** Next episode for a manual skip, with the playlist context to keep. Ignores the auto-play setting. */
    private fun manualNext(cur: Long): Pair<Long, Long?>? {
        val ctx = contextPlaylist
        if (ctx != null && ctx != Db.UP_NEXT) {
            db.nextInPlaylist(ctx, cur)?.takeIf { it != cur }?.let { return it to ctx }
        }
        db.nextInPlaylist(Db.UP_NEXT, cur)?.takeIf { it != cur }?.let { return it to null }
        return showNext(cur)?.let { it to null }
    }

    fun setSpeed(s: Float) {
        val v = s.coerceIn(0.5f, 3f)
        db.setSetting("speed", "%.1f".format(java.util.Locale.US, v))
        player.setPlaybackSpeed(v)
    }

    /** Call after Up Next / playlists / auto-play setting change so the queued next item is right. */
    fun refreshNext(sync: Boolean = true) {
        val cur = currentId
        val next = cur?.let { nextId(it) }
        queuedNextId = next // set before the sync, so its saved file is kept
        if (sync) Downloads.sync(this, currentId)
        if (cur == null) return
        val idx = player.currentMediaItemIndex
        if (player.mediaItemCount > idx + 1) player.removeMediaItems(idx + 1, player.mediaItemCount)
        next?.let { n -> db.episode(n)?.let { player.addMediaItem(item(it)) } }
    }

    // ================= rules =================
    private fun item(ep: Episode) = MediaItem.Builder()
        .setMediaId(ep.id.toString())
        .setUri(Downloads.local(this, ep.id)?.let { Uri.fromFile(it) } ?: Uri.parse(ep.audioUrl))
        .setMediaMetadata(MediaMetadata.Builder().setTitle(ep.title).setArtist(ep.podcastTitle)
            .setAlbumTitle(ep.podcastTitle).build())
        .build()

    private fun nextId(cur: Long): Long? {
        if (db.setting("autoplay") != "1") return null
        val ctx = contextPlaylist
        if (ctx != null && ctx != Db.UP_NEXT) {
            db.nextInPlaylist(ctx, cur)?.let { return it }
        }
        var n = db.nextInPlaylist(Db.UP_NEXT, cur)
        if (n == cur) n = db.nextInPlaylist(Db.UP_NEXT, cur)
        n?.takeIf { it != cur }?.let { return it }
        // Up Next is empty: carry on with the next unplayed episode of the same show, like the Next button.
        return showNext(cur)
    }

    /** The next unplayed episode of the same show after [cur], in the order the show's list uses. */
    private fun showNext(cur: Long): Long? {
        val ep = db.episode(cur) ?: return null
        val list = db.episodesFor(ep.podcastId)
        val i = list.indexOfFirst { it.id == cur }
        if (i < 0) return null
        return list.drop(i + 1).firstOrNull { !it.played && it.id != cur }?.id
    }

    private fun finished(id: Long) {
        db.setPlayed(id, true)
        if (db.setting("remove_played_from_up_next") == "1") db.removeFromPlaylist(Db.UP_NEXT, id)
    }

    private fun remember() {
        db.setSetting("last_episode", currentId?.toString() ?: "")
        db.setSetting("last_context", contextPlaylist?.toString() ?: "")
    }

    private fun restoreLast() {
        val id = db.setting("last_episode").toLongOrNull()?.takeIf { db.episode(it) != null }
            ?: db.nextInPlaylist(Db.UP_NEXT, null) ?: return
        val ep = db.episode(id) ?: return
        currentId = id
        contextPlaylist = db.setting("last_context").toLongOrNull()
        player.setMediaItems(listOf(item(ep)), 0, ep.positionMs)
        player.setPlaybackSpeed(db.setting("speed").toFloatOrNull() ?: 1f)
        player.prepare() // ready but paused; the notification/headset "play" resumes it
        refreshNext()
    }

    private fun savePosition() {
        val id = currentId ?: return
        if (!::player.isInitialized || player.mediaItemCount == 0) return
        if (player.currentMediaItem?.mediaId != id.toString()) return
        val pos = player.currentPosition
        val dur = player.duration.takeIf { it != C.TIME_UNSET } ?: 0L
        if (dur > 0 && pos > dur * 0.95) finished(id) else if (pos > 0) db.savePosition(id, pos, dur)
    }

    private val tick = object : Runnable {
        override fun run() {
            beats++
            if (player.isPlaying) {
                savePosition()
                val pos = player.currentPosition
                if (pos > lastGoodPos + 30_000) { errorRetries = 0; errorStreakStart = 0 }
                if (retryLock.isHeld) retryLock.release()
                lastGoodPos = pos
            }
            if (beats % 6 == 0 && NightOwlSchedule.apply(db)) WidgetUi.push(this@PlaybackService)
            checkSleep()
            if (pausedBy == "focus" && canAutoResume()) {
                // Resume once nothing else has been playing for 30 s (the call, alarm or other app is done).
                quietChecks = if (audio.isMusicActive || audio.mode != AudioManager.MODE_NORMAL) 0 else quietChecks + 1
                if (quietChecks >= 3) autoResume("the other audio stopped")
            } else if (pausedBy.isNotEmpty() && !canAutoResume()) {
                clearAutoResume()
            }
            if (beats % 6 == 0 && (player.playWhenReady || player.isPlaying)) {
                AppLog.i("heartbeat #$currentId pos=${player.currentPosition / 1000}s buf=${player.bufferedPosition / 1000}s " +
                        "state=${stateName(player.playbackState)} playing=${player.isPlaying} " +
                        "suppressed=${player.playbackSuppressionReason}" +
                        if (beats % 60 == 0) " fg=${inForeground()} | ${AppLog.deviceState(this@PlaybackService)}" else "")
            }
            handler.postDelayed(this, 10_000)
        }
    }

    // ================= player events =================
    override fun onMediaItemTransition(mediaItem: MediaItem?, reason: Int) {
        val newId = mediaItem?.mediaId?.toLongOrNull() ?: return
        val prev = currentId
        if (reason == Player.MEDIA_ITEM_TRANSITION_REASON_AUTO || reason == Player.MEDIA_ITEM_TRANSITION_REASON_SEEK) {
            AppLog.i("advance #$prev -> #$newId (${if (reason == Player.MEDIA_ITEM_TRANSITION_REASON_AUTO) "ended" else "skipped"})")
            if (prev != null && prev != newId) { pushHistory(prev, 0); finished(prev) }
            currentId = newId
            val ctx = contextPlaylist
            if (ctx != null && !db.contains(ctx, newId)) contextPlaylist = null
            val idx = player.currentMediaItemIndex
            if (idx > 0) player.removeMediaItems(0, idx)
            refreshNext()
            errorRetries = 0
            errorStreakStart = 0
            lastGoodPos = 0
            remember()
        }
    }

    override fun onPlaybackStateChanged(state: Int) {
        AppLog.i("state ${stateName(state)} #$currentId pos=${player.currentPosition / 1000}s")
        if (state == Player.STATE_ENDED && station != null) {
            AppLog.w("radio stream ended, reconnecting")
            handler.postDelayed({ if (station != null) { player.prepare(); player.play() } }, 3000)
            return
        }
        if (state == Player.STATE_ENDED) {
            currentId?.let { finished(it) }
            AppLog.i("queue finished")
        }
    }

    override fun onMediaMetadataChanged(mediaMetadata: MediaMetadata) = WidgetUi.push(this)

    override fun onIsPlayingChanged(isPlaying: Boolean) {
        WidgetUi.push(this)
        AppLog.i("isPlaying=$isPlaying pos=${player.currentPosition / 1000}s")
        if (!isPlaying) savePosition()
    }

    override fun onPlayWhenReadyChanged(playWhenReady: Boolean, reason: Int) {
        val why = when (reason) {
            Player.PLAY_WHEN_READY_CHANGE_REASON_USER_REQUEST -> "user"
            Player.PLAY_WHEN_READY_CHANGE_REASON_AUDIO_FOCUS_LOSS -> "audio focus lost (call/other app)"
            Player.PLAY_WHEN_READY_CHANGE_REASON_AUDIO_BECOMING_NOISY -> "headphones unplugged/disconnected"
            Player.PLAY_WHEN_READY_CHANGE_REASON_END_OF_MEDIA_ITEM -> "end of item"
            Player.PLAY_WHEN_READY_CHANGE_REASON_REMOTE -> "remote"
            else -> "reason $reason"
        }
        AppLog.i("playWhenReady=$playWhenReady ($why)")
        if (!playWhenReady && reason == Player.PLAY_WHEN_READY_CHANGE_REASON_END_OF_MEDIA_ITEM && sleepEndOfEpisode) {
            AppLog.i("sleep timer: paused at the end of the episode")
            sleepEndOfEpisode = false
            player.pauseAtEndOfMediaItems = false
        }
        if (!playWhenReady && fading) { sleepAt = 0; stopFade() } // paused during the fade: timer done
        when {
            playWhenReady -> clearAutoResume()
            reason == Player.PLAY_WHEN_READY_CHANGE_REASON_AUDIO_BECOMING_NOISY -> markPausedBy("noisy")
            reason == Player.PLAY_WHEN_READY_CHANGE_REASON_AUDIO_FOCUS_LOSS -> markPausedBy("focus")
            else -> clearAutoResume() // a pause by the user cancels any pending auto-resume
        }
        WidgetUi.push(this)
    }

    override fun onPlaybackSuppressionReasonChanged(reason: Int) {
        if (reason != Player.PLAYBACK_SUPPRESSION_REASON_NONE) AppLog.w("playback suppressed: reason $reason")
    }

    override fun onPlayerError(error: PlaybackException) {
        AppLog.e("player error ${error.errorCodeName} at ${player.currentPosition / 1000}s", error)
        val now = SystemClock.elapsedRealtime()
        if (errorStreakStart == 0L) errorStreakStart = now
        val elapsed = now - errorStreakStart
        // Keep trying for 30 min; if there's nothing to skip to, keep trying this episode for 2 hours.
        val budget = if (player.hasNextMediaItem()) 30 * 60_000L else 2 * 60 * 60_000L
        if (elapsed > budget) {
            if (retryLock.isHeld) retryLock.release()
            errorRetries = 0
            errorStreakStart = 0
            if (player.hasNextMediaItem()) {
                AppLog.e("giving up on #$currentId after ${elapsed / 60_000} min of errors; skipping")
                player.seekToNextMediaItem(); player.prepare(); player.play()
            } else {
                AppLog.e("giving up on #$currentId after ${elapsed / 60_000} min of errors; nothing to skip to")
            }
            return
        }
        errorRetries++
        // An error long after the last attempt (it played or buffered a while): try again straight away.
        // Errors in quick succession back off, up to a minute apart.
        val quick = now - lastPrepareAt < 30_000
        val delay = if (!quick) 0L else minOf(60_000L, 3_000L * (1L shl minOf(errorRetries - 1, 5)))
        AppLog.w("retry $errorRetries in ${delay / 1000}s (errors for ${elapsed / 1000}s)")
        // Hold the CPU awake through the wait, or a sleeping phone won't run the retry until morning.
        retryLock.acquire(delay + 60_000L)
        handler.postDelayed({
            if (player.playbackState == Player.STATE_IDLE && player.playWhenReady && player.mediaItemCount > 0) {
                lastPrepareAt = SystemClock.elapsedRealtime()
                player.prepare(); player.play()
            }
        }, delay)
    }

    // ================= sleep timer =================
    /** elapsedRealtime when playback pauses; 0 = no timed sleep. */
    var sleepAt = 0L
        private set
    /** Pause when the current episode ends. */
    var sleepEndOfEpisode = false
        private set
    private val FADE_MS = 30_000L
    private var fading = false

    /** [ms] from now (null = off), or pause at the end of this episode. */
    fun setSleepTimer(ms: Long?, endOfEpisode: Boolean = false) {
        stopFade()
        sleepEndOfEpisode = endOfEpisode
        player.pauseAtEndOfMediaItems = endOfEpisode
        sleepAt = if (ms != null && ms > 0) SystemClock.elapsedRealtime() + ms else 0L
        AppLog.i("sleep timer: " + when {
            endOfEpisode -> "end of episode"
            sleepAt > 0 -> "${ms!! / 60_000} min"
            else -> "off"
        })
    }

    /** "off", "end of episode", or "23 min left". */
    fun sleepLabel(): String = when {
        sleepEndOfEpisode -> "end of episode"
        sleepAt > 0 -> "${((sleepAt - SystemClock.elapsedRealtime()).coerceAtLeast(0) + 59_999) / 60_000} min left"
        else -> "off"
    }

    /** Called from the 10-second tick: start the fade in the last 30 seconds. */
    private fun checkSleep() {
        if (sleepAt == 0L || fading) return
        if (!player.playWhenReady) {
            // Paused anyway; the timer keeps counting, and runs out quietly if it's still paused then.
            if (SystemClock.elapsedRealtime() >= sleepAt) { sleepAt = 0; AppLog.i("sleep timer: ran out while paused") }
            return
        }
        if (sleepAt - SystemClock.elapsedRealtime() <= FADE_MS) { fading = true; handler.post(fade) }
    }

    private val fade = object : Runnable {
        override fun run() {
            if (!fading) return
            val left = sleepAt - SystemClock.elapsedRealtime()
            if (left <= 0) {
                AppLog.i("sleep timer: paused")
                sleepAt = 0
                stopFade()
                player.pause()
                return
            }
            player.volume = (left.toFloat() / FADE_MS).coerceIn(0f, 1f)
            handler.postDelayed(this, 500)
        }
    }

    private fun stopFade() {
        fading = false
        handler.removeCallbacks(fade)
        player.volume = 1f
    }

    // ================= auto-resume =================
    private fun markPausedBy(why: String) {
        if (db.setting("auto_resume") == "0") return
        pausedBy = why
        pausedAt = SystemClock.elapsedRealtime()
        quietChecks = 0
        AppLog.i("will auto-resume for 10 min if the ${if (why == "noisy") "headphones come back" else "other audio stops"}")
    }

    private fun clearAutoResume() { pausedBy = ""; quietChecks = 0 }

    private fun canAutoResume() = pausedBy.isNotEmpty() && !player.playWhenReady && player.mediaItemCount > 0 &&
            SystemClock.elapsedRealtime() - pausedAt < RESUME_WINDOW_MS && db.setting("auto_resume") != "0"

    private fun autoResume(why: String) {
        AppLog.i("auto-resume: $why")
        clearAutoResume()
        if (player.playbackState == Player.STATE_IDLE) player.prepare()
        player.play()
    }

    private fun stateName(s: Int) = when (s) {
        Player.STATE_IDLE -> "IDLE"; Player.STATE_BUFFERING -> "BUFFERING"
        Player.STATE_READY -> "READY"; Player.STATE_ENDED -> "ENDED"; else -> "?$s"
    }
}
