package app.podlite

import android.content.Context
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.os.Handler
import android.os.Looper
import java.io.File
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL
import java.util.concurrent.Executors

/**
 * Keeps the episode that's playing plus the next few in Up Next saved on the phone, so a Wi-Fi
 * outage overnight doesn't stop playback. Files live in the app's own storage and are deleted
 * as soon as they're no longer coming up. One download at a time, on its own thread.
 *
 * Settings: download_ahead (0 = off), download_wifi_only ("1" = skip on mobile data).
 */
object Downloads {
    private const val MAX_BYTES = 2_000_000_000L
    private val worker = Executors.newSingleThreadExecutor()
    private val main = Handler(Looper.getMainLooper())
    @Volatile private var wanted: List<Long> = emptyList()
    @Volatile private var keep: Set<Long> = emptySet()

    private fun dir(ctx: Context) =
        File(ctx.getExternalFilesDir(null) ?: ctx.filesDir, "downloads").apply { mkdirs() }

    private fun file(ctx: Context, id: Long) = File(dir(ctx), "$id.media")

    /** The saved copy of an episode, or null if it isn't fully downloaded. */
    fun local(ctx: Context, id: Long): File? = file(ctx, id).takeIf { it.isFile && it.length() > 0 }

    /** Work out what should be saved and fetch/delete to match. Cheap; call whenever the queue changes. */
    fun sync(ctx: Context, currentId: Long?) {
        val app = ctx.applicationContext
        val db = Db.get(app)
        val ahead = db.setting("download_ahead").toIntOrNull()?.coerceIn(0, 10) ?: 2
        val want = LinkedHashSet<Long>()
        if (ahead > 0) {
            currentId?.let { want += it }
            db.playlistEpisodes(Db.UP_NEXT).asSequence()
                .filter { !it.played && it.id != currentId }.take(ahead).forEach { want += it.id }
        }
        wanted = want.toList()
        // never delete the file that's playing, or the one queued to play after it
        keep = want + listOfNotNull(currentId, PlaybackService.instance?.queuedNextId)
        worker.execute { runCatching { work(app) }.onFailure { AppLog.w("downloads: $it") } }
    }

    private fun work(ctx: Context) {
        val keepNow = keep
        dir(ctx).listFiles()?.forEach { f ->
            val id = f.name.substringBefore('.').toLongOrNull()
            if (id == null || id !in keepNow) { f.delete() }
        }
        val db = Db.get(ctx)
        if (db.setting("download_wifi_only") != "0" && metered(ctx)) return
        var got = false
        for (id in wanted) {
            if (id !in wanted || local(ctx, id) != null) continue
            val ep = db.episode(id) ?: continue
            if (!ep.audioUrl.startsWith("http")) continue
            try {
                if (fetch(ctx, id, ep.audioUrl)) { got = true; AppLog.i("saved #$id for offline") }
            } catch (e: Exception) {
                AppLog.w("download #$id failed: $e")
                File(dir(ctx), "$id.part").delete()
            }
        }
        // let the player pick up the saved copy for the queued next episode
        if (got) main.post { PlaybackService.instance?.refreshNext(sync = false) }
    }

    /** Returns true when the file was saved; false if it stopped because it's no longer wanted. */
    private fun fetch(ctx: Context, id: Long, url: String): Boolean {
        var u = url
        var conn: HttpURLConnection? = null
        for (hop in 0 until 8) { // follow redirects, including http <-> https (podcast trackers)
            val c = URL(u).openConnection() as HttpURLConnection
            c.instanceFollowRedirects = false
            c.connectTimeout = 20_000
            c.readTimeout = 60_000
            c.setRequestProperty("User-Agent", Net.UA)
            val code = c.responseCode
            if (code in 300..399) {
                u = URL(URL(u), c.getHeaderField("Location") ?: throw IOException("redirect without location")).toString()
                c.disconnect()
                continue
            }
            if (code !in 200..299) { c.disconnect(); throw IOException("HTTP $code") }
            conn = c
            break
        }
        val c = conn ?: throw IOException("too many redirects")
        if (c.contentLengthLong > MAX_BYTES) { c.disconnect(); throw IOException("too large") }
        val part = File(dir(ctx), "$id.part")
        try {
            c.inputStream.use { input ->
                part.outputStream().use { out ->
                    val buf = ByteArray(64 * 1024)
                    var total = 0L
                    while (true) {
                        val n = input.read(buf)
                        if (n < 0) break
                        out.write(buf, 0, n)
                        total += n
                        if (total > MAX_BYTES) throw IOException("too large")
                        if (id !in wanted) { part.delete(); return false }
                    }
                }
            }
        } finally { c.disconnect() }
        if (!part.renameTo(file(ctx, id))) throw IOException("could not save file")
        return true
    }

    private fun metered(ctx: Context): Boolean {
        val cm = ctx.getSystemService(ConnectivityManager::class.java) ?: return true
        val caps = cm.getNetworkCapabilities(cm.activeNetwork) ?: return true
        return !caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_NOT_METERED)
    }
}
