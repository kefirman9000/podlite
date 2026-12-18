package app.podlite

import android.content.ContentValues
import android.database.sqlite.SQLiteDatabase
import org.json.JSONArray
import org.json.JSONObject
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * Backup file shared with the PC app (same JSON). Episodes are matched by (feed URL, guid).
 * Import merges — nothing already on the phone is deleted. Positions in the file are seconds.
 */
object Backup {
    private const val FORMAT = "podlite-backup"
    private val SETTINGS = listOf("accent", "speed", "skip_back", "skip_forward", "autoplay", "country", "video",
        "viz", "night_owl", "remove_played_from_up_next", "night_owl_auto", "night_owl_from", "night_owl_to",
        "download_ahead", "download_wifi_only")

    data class Result(val newPodcasts: List<Long>, val episodes: Int, val playlists: Int, val radio: Int)

    fun export(db: Db): String {
        val r = db.readableDatabase
        val feedOf = HashMap<Long, String>()
        val pods = JSONArray()
        r.rawQuery("SELECT id, feed_url, title, author, itunes_id, genres FROM podcasts", null).use { c ->
            while (c.moveToNext()) {
                feedOf[c.getLong(0)] = c.getString(1)
                pods.put(JSONObject().put("feed_url", c.getString(1)).put("title", c.getString(2))
                    .put("author", c.getString(3)).put("itunes_id", c.getString(4)).put("genres", c.getString(5)))
            }
        }
        val inLists = HashSet<Long>()
        r.rawQuery("SELECT episode_id FROM playlist_items", null).use { c -> while (c.moveToNext()) inLists += c.getLong(0) }
        val key = HashMap<Long, Pair<String, String>>()
        val eps = JSONArray()
        r.rawQuery("SELECT id, podcast_id, guid, title, pub_ts, duration, audio_url, position_ms, played FROM episodes", null).use { c ->
            while (c.moveToNext()) {
                val id = c.getLong(0)
                val feed = feedOf[c.getLong(1)] ?: ""
                key[id] = feed to c.getString(2)
                val played = c.getInt(8) != 0
                val pos = c.getLong(7)
                if (played || pos > 5000 || id in inLists) {
                    eps.put(JSONObject().put("feed", feed).put("guid", c.getString(2)).put("title", c.getString(3))
                        .put("pub", c.getLong(4) / 1000.0).put("duration", c.getLong(5)).put("url", c.getString(6))
                        .put("position", pos / 1000.0).put("played", played))
                }
            }
        }
        val pls = JSONArray()
        for (pl in db.playlists()) {
            val items = JSONArray()
            r.rawQuery("SELECT episode_id FROM playlist_items WHERE playlist_id=? ORDER BY pos", arrayOf(pl.id.toString())).use { c ->
                while (c.moveToNext()) key[c.getLong(0)]?.let { items.put(JSONObject().put("feed", it.first).put("guid", it.second)) }
            }
            pls.put(JSONObject().put("name", pl.name).put("up_next", pl.builtin).put("items", items))
        }
        val radio = JSONArray()
        for (s in db.radioFavs()) radio.put(JSONObject().put("uuid", s.uuid).put("name", s.name).put("url", s.url)
            .put("tags", s.tags).put("country", s.country).put("codec", s.codec).put("bitrate", s.bitrate))
        val settings = JSONObject().apply { SETTINGS.forEach { put(it, db.setting(it)) } }
        return JSONObject().put("format", FORMAT).put("version", 1)
            .put("exported", SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ss", Locale.US).format(Date())).put("from", "android")
            .put("podcasts", pods).put("episodes", eps).put("playlists", pls).put("radio", radio)
            .put("settings", settings).toString(1)
    }

    fun import(db: Db, text: String): Result {
        val o = JSONObject(text)
        if (o.optString("format") != FORMAT) throw IllegalArgumentException("Not a PodLite backup file")
        val w = db.writableDatabase
        val newPods = mutableListOf<Long>()
        val pods = o.optJSONArray("podcasts") ?: JSONArray()
        for (i in 0 until pods.length()) {
            val p = pods.getJSONObject(i)
            val feed = p.optString("feed_url")
            if (feed.isEmpty() || db.podcastByFeed(feed) != null) continue
            newPods += db.addPodcast(feed, p.optString("title"), p.optString("author"), p.optString("itunes_id"), p.optString("genres"))
        }
        val pidOf = HashMap<String, Long>()
        w.rawQuery("SELECT id, feed_url FROM podcasts", null).use { c -> while (c.moveToNext()) pidOf[c.getString(1)] = c.getLong(0) }

        fun epId(feed: String, guid: String, e: JSONObject?): Long? {
            val pid = pidOf[feed] ?: return null
            w.rawQuery("SELECT id FROM episodes WHERE podcast_id=? AND guid=?", arrayOf(pid.toString(), guid)).use { c ->
                if (c.moveToFirst()) return c.getLong(0)
            }
            if (e == null) return null
            return w.insertWithOnConflict("episodes", null, ContentValues().apply {
                put("podcast_id", pid); put("guid", guid); put("title", e.optString("title"))
                put("pub_ts", (e.optDouble("pub", 0.0) * 1000).toLong()); put("duration", e.optLong("duration"))
                put("audio_url", e.optString("url"))
            }, SQLiteDatabase.CONFLICT_IGNORE).takeIf { it > 0 }
        }

        var nEps = 0
        val eps = o.optJSONArray("episodes") ?: JSONArray()
        w.beginTransaction()
        try {
            for (i in 0 until eps.length()) {
                val e = eps.getJSONObject(i)
                val id = epId(e.optString("feed"), e.optString("guid"), e) ?: continue
                if (e.optBoolean("played")) w.execSQL("UPDATE episodes SET played=1, position_ms=0 WHERE id=?", arrayOf<Any>(id))
                else {
                    val ms = (e.optDouble("position", 0.0) * 1000).toLong()
                    if (ms > 5000) w.execSQL("UPDATE episodes SET position_ms=MAX(position_ms, ?) WHERE id=? AND played=0",
                        arrayOf<Any>(ms, id))
                }
                nEps++
            }
            w.setTransactionSuccessful()
        } finally { w.endTransaction() }

        val pls = o.optJSONArray("playlists") ?: JSONArray()
        for (i in 0 until pls.length()) {
            val pl = pls.getJSONObject(i)
            val plid = if (pl.optBoolean("up_next")) Db.UP_NEXT
            else db.playlists().firstOrNull { !it.builtin && it.name == pl.optString("name") }?.id
                ?: db.createPlaylist(pl.optString("name").ifEmpty { "Imported" })
            val have = db.playlistEpisodes(plid).map { it.id }.toSet()
            val items = pl.optJSONArray("items") ?: JSONArray()
            val ids = (0 until items.length()).mapNotNull {
                val it2 = items.getJSONObject(it)
                epId(it2.optString("feed"), it2.optString("guid"), null)
            }.filter { it !in have }
            if (ids.isNotEmpty()) db.addToPlaylist(plid, ids)
        }

        val radio = o.optJSONArray("radio") ?: JSONArray()
        for (i in 0 until radio.length()) {
            val s = radio.getJSONObject(i)
            if (s.optString("uuid").isEmpty() || s.optString("url").isEmpty()) continue
            db.addRadioFav(Station(s.optString("uuid"), s.optString("name"), s.optString("url"), s.optString("tags"),
                s.optString("country"), s.optString("codec"), s.optInt("bitrate")))
        }
        o.optJSONObject("settings")?.let { st ->
            for (k in SETTINGS) { val v = st.optString(k); if (v.isNotEmpty()) db.setSetting(k, v) }
        }
        return Result(newPods, nEps, pls.length(), radio.length())
    }
}
