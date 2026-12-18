package app.podlite

import android.content.ContentValues
import android.content.Context
import android.database.Cursor
import android.database.sqlite.SQLiteDatabase
import android.database.sqlite.SQLiteOpenHelper

data class Podcast(
    val id: Long, val feedUrl: String, val title: String, val author: String, val description: String,
    val itunesId: String, val genres: String, val etag: String, val lastModified: String,
    val lastRefresh: Long, val unplayed: Int = 0,
)

data class Episode(
    val id: Long, val podcastId: Long, val title: String, val pubTs: Long, val duration: Long,
    val audioUrl: String, val positionMs: Long, val played: Boolean, val description: String,
    val podcastTitle: String,
)

data class Playlist(val id: Long, val name: String, val builtin: Boolean, val count: Int)

/** SQLite store. Thread-safe (SQLiteDatabase serializes access). */
class Db private constructor(ctx: Context) : SQLiteOpenHelper(ctx, "podlite.db", null, 2) {

    companion object {
        const val UP_NEXT = 1L
        @Volatile private var inst: Db? = null
        fun get(ctx: Context): Db = inst ?: synchronized(this) { inst ?: Db(ctx.applicationContext).also { inst = it } }

        val DEFAULTS = mapOf(
            "country" to "us", "autoplay" to "1", "remove_played_from_up_next" to "1", "skip_back" to "15",
            "skip_forward" to "30", "speed" to "1.0", "max_eps" to "300", "accent" to "#39FF14",
            "night_owl_from" to "22:00", "night_owl_to" to "07:00", "download_ahead" to "2", "download_wifi_only" to "1",
        )
    }

    override fun onConfigure(db: SQLiteDatabase) {
        db.setForeignKeyConstraintsEnabled(true)
        db.enableWriteAheadLogging()
    }

    override fun onCreate(db: SQLiteDatabase) {
        db.execSQL("""CREATE TABLE podcasts (id INTEGER PRIMARY KEY, feed_url TEXT UNIQUE NOT NULL,
            title TEXT NOT NULL DEFAULT '', author TEXT NOT NULL DEFAULT '', description TEXT NOT NULL DEFAULT '',
            itunes_id TEXT NOT NULL DEFAULT '', genres TEXT NOT NULL DEFAULT '', etag TEXT NOT NULL DEFAULT '',
            last_modified TEXT NOT NULL DEFAULT '', last_refresh INTEGER NOT NULL DEFAULT 0)""")
        db.execSQL("""CREATE TABLE episodes (id INTEGER PRIMARY KEY,
            podcast_id INTEGER NOT NULL REFERENCES podcasts(id) ON DELETE CASCADE, guid TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '', pub_ts INTEGER NOT NULL DEFAULT 0, duration INTEGER NOT NULL DEFAULT 0,
            audio_url TEXT NOT NULL DEFAULT '', description TEXT NOT NULL DEFAULT '',
            position_ms INTEGER NOT NULL DEFAULT 0, played INTEGER NOT NULL DEFAULT 0, UNIQUE(podcast_id, guid))""")
        db.execSQL("CREATE INDEX ix_ep_pod ON episodes(podcast_id, pub_ts DESC)")
        db.execSQL("CREATE INDEX ix_ep_date ON episodes(pub_ts DESC)")
        db.execSQL("CREATE TABLE playlists (id INTEGER PRIMARY KEY, name TEXT NOT NULL, builtin INTEGER NOT NULL DEFAULT 0)")
        db.execSQL("""CREATE TABLE playlist_items (playlist_id INTEGER NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
            episode_id INTEGER NOT NULL REFERENCES episodes(id) ON DELETE CASCADE, pos REAL NOT NULL,
            PRIMARY KEY (playlist_id, episode_id))""")
        db.execSQL("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        db.execSQL("INSERT INTO playlists(id, name, builtin) VALUES (1, 'Up Next', 1)")
        createRadio(db)
    }

    private fun createRadio(db: SQLiteDatabase) {
        db.execSQL("""CREATE TABLE IF NOT EXISTS radio_favs (uuid TEXT PRIMARY KEY, name TEXT NOT NULL, url TEXT NOT NULL,
            tags TEXT NOT NULL DEFAULT '', country TEXT NOT NULL DEFAULT '', codec TEXT NOT NULL DEFAULT '',
            bitrate INTEGER NOT NULL DEFAULT 0)""")
    }

    override fun onOpen(db: SQLiteDatabase) {
        super.onOpen(db)
        // older builds called this setting "remove_played"; the Windows app and backups use the long name
        if (!db.isReadOnly) {
            db.execSQL("UPDATE OR IGNORE settings SET key='remove_played_from_up_next' WHERE key='remove_played'")
            db.execSQL("DELETE FROM settings WHERE key='remove_played'")
        }
    }

    override fun onUpgrade(db: SQLiteDatabase, oldVersion: Int, newVersion: Int) {
        if (oldVersion < 2) createRadio(db)
    }

    // ---------- radio ----------
    fun radioFavs(): List<Station> = r.rawQuery(
        "SELECT uuid, name, url, tags, country, codec, bitrate FROM radio_favs ORDER BY lower(name)", null).use { c ->
        buildList { while (c.moveToNext()) add(Station(c.getString(0), c.getString(1), c.getString(2), c.getString(3),
            c.getString(4), c.getString(5), c.getInt(6))) }
    }

    fun radioFavIds(): Set<String> = r.rawQuery("SELECT uuid FROM radio_favs", null).use { c ->
        buildSet { while (c.moveToNext()) add(c.getString(0)) }
    }

    fun addRadioFav(s: Station) {
        w.insertWithOnConflict("radio_favs", null, ContentValues().apply {
            put("uuid", s.uuid); put("name", s.name); put("url", s.url); put("tags", s.tags)
            put("country", s.country); put("codec", s.codec); put("bitrate", s.bitrate)
        }, SQLiteDatabase.CONFLICT_REPLACE)
    }

    fun removeRadioFav(uuid: String) { w.delete("radio_favs", "uuid=?", arrayOf(uuid)) }

    private val r get() = readableDatabase
    private val w get() = writableDatabase

    // ---------- settings ----------
    fun setting(key: String): String =
        r.rawQuery("SELECT value FROM settings WHERE key=?", arrayOf(key)).use { if (it.moveToFirst()) it.getString(0) else null }
            ?: DEFAULTS[key] ?: ""

    fun setSetting(key: String, value: String) {
        w.insertWithOnConflict("settings", null, ContentValues().apply { put("key", key); put("value", value) },
            SQLiteDatabase.CONFLICT_REPLACE)
    }

    fun allSettings(): String = r.rawQuery("SELECT key, value FROM settings", null).use { c ->
        buildList { while (c.moveToNext()) add("${c.getString(0)}=${c.getString(1)}") }.joinToString(", ")
    }

    // ---------- podcasts ----------
    private fun Cursor.podcast() = Podcast(
        getLong(0), getString(1), getString(2), getString(3), getString(4), getString(5), getString(6),
        getString(7), getString(8), getLong(9), if (columnCount > 10) getInt(10) else 0)

    private val podCols = "p.id, p.feed_url, p.title, p.author, p.description, p.itunes_id, p.genres, p.etag, p.last_modified, p.last_refresh"

    fun podcasts(): List<Podcast> = r.rawQuery(
        "SELECT $podCols, (SELECT COUNT(*) FROM episodes e WHERE e.podcast_id=p.id AND e.played=0) FROM podcasts p ORDER BY lower(p.title)",
        null).use { c -> buildList { while (c.moveToNext()) add(c.podcast()) } }

    fun podcast(id: Long): Podcast? =
        r.rawQuery("SELECT $podCols FROM podcasts p WHERE id=?", arrayOf(id.toString())).use { if (it.moveToFirst()) it.podcast() else null }

    fun podcastByFeed(url: String): Podcast? =
        r.rawQuery("SELECT $podCols FROM podcasts p WHERE feed_url=?", arrayOf(url)).use { if (it.moveToFirst()) it.podcast() else null }

    fun addPodcast(feedUrl: String, title: String, author: String, itunesId: String, genres: String): Long {
        podcastByFeed(feedUrl)?.let { return it.id }
        return w.insert("podcasts", null, ContentValues().apply {
            put("feed_url", feedUrl); put("title", title); put("author", author); put("itunes_id", itunesId); put("genres", genres)
        })
    }

    fun removePodcast(id: Long) { w.delete("podcasts", "id=?", arrayOf(id.toString())) }

    fun touchRefresh(id: Long) {
        w.execSQL("UPDATE podcasts SET last_refresh=? WHERE id=?", arrayOf<Any>(System.currentTimeMillis(), id))
    }

    /** Store a parsed feed. Returns number of new episodes. */
    fun storeFeed(id: Long, f: Feed, etag: String, lastModified: String): Int {
        val maxEps = setting("max_eps").toIntOrNull() ?: 300
        var added = 0
        val db = w
        db.beginTransaction()
        try {
            val p = podcast(id) ?: return 0
            db.update("podcasts", ContentValues().apply {
                put("title", f.title.ifEmpty { p.title }); put("author", f.author.ifEmpty { p.author })
                put("description", f.description); put("etag", etag); put("last_modified", lastModified)
                put("last_refresh", System.currentTimeMillis())
                if (p.genres.isEmpty()) put("genres", f.genres)
            }, "id=?", arrayOf(id.toString()))
            for (e in f.episodes.take(maxEps)) {
                val cv = ContentValues().apply {
                    put("podcast_id", id); put("guid", e.guid); put("title", e.title); put("pub_ts", e.pubTs)
                    put("duration", e.duration); put("audio_url", e.audioUrl); put("description", e.description)
                }
                if (db.insertWithOnConflict("episodes", null, cv, SQLiteDatabase.CONFLICT_IGNORE) != -1L) added++
                else db.execSQL(
                    "UPDATE episodes SET title=?, audio_url=?, description=?, duration=CASE WHEN ?>0 THEN ? ELSE duration END WHERE podcast_id=? AND guid=?",
                    arrayOf<Any>(e.title, e.audioUrl, e.description, e.duration, e.duration, id, e.guid))
            }
            db.setTransactionSuccessful()
        } finally { db.endTransaction() }
        return added
    }

    // ---------- episodes ----------
    private val epCols = """e.id, e.podcast_id, e.title, e.pub_ts, e.duration, e.audio_url, e.position_ms, e.played,
        e.description, p.title FROM episodes e JOIN podcasts p ON p.id=e.podcast_id"""

    private fun Cursor.episode() = Episode(getLong(0), getLong(1), getString(2), getLong(3), getLong(4), getString(5),
        getLong(6), getInt(7) != 0, getString(8), getString(9))

    private fun eps(sql: String, vararg args: String): List<Episode> =
        r.rawQuery(sql, args).use { c -> buildList { while (c.moveToNext()) add(c.episode()) } }

    fun episodesFor(pid: Long) = eps("SELECT $epCols WHERE e.podcast_id=? ORDER BY e.pub_ts DESC LIMIT 1000", pid.toString())
    fun newEpisodes() = eps("SELECT $epCols WHERE e.played=0 ORDER BY e.pub_ts DESC LIMIT 200")
    fun inProgress() = eps("SELECT $epCols WHERE e.played=0 AND e.position_ms>5000 ORDER BY e.pub_ts DESC LIMIT 100")
    fun episode(id: Long) = eps("SELECT $epCols WHERE e.id=?", id.toString()).firstOrNull()
    fun searchEpisodes(q: String) = eps("SELECT $epCols WHERE e.title LIKE ? OR p.title LIKE ? ORDER BY e.pub_ts DESC LIMIT 200", "%$q%", "%$q%")

    fun savePosition(id: Long, posMs: Long, durMs: Long) {
        w.execSQL("UPDATE episodes SET position_ms=?, duration=CASE WHEN duration=0 AND ?>0 THEN ? ELSE duration END WHERE id=?",
            arrayOf<Any>(posMs, durMs / 1000, durMs / 1000, id))
    }

    fun setPlayed(id: Long, played: Boolean) {
        w.execSQL("UPDATE episodes SET played=?, position_ms=0 WHERE id=?", arrayOf<Any>(if (played) 1 else 0, id))
    }

    fun markAllPlayed(pid: Long) { w.execSQL("UPDATE episodes SET played=1, position_ms=0 WHERE podcast_id=?", arrayOf<Any>(pid)) }

    // ---------- playlists ----------
    fun playlists(): List<Playlist> = r.rawQuery(
        "SELECT pl.id, pl.name, pl.builtin, (SELECT COUNT(*) FROM playlist_items i WHERE i.playlist_id=pl.id) FROM playlists pl ORDER BY pl.builtin DESC, lower(pl.name)",
        null).use { c -> buildList { while (c.moveToNext()) add(Playlist(c.getLong(0), c.getString(1), c.getInt(2) != 0, c.getInt(3))) } }

    fun playlist(id: Long) = playlists().firstOrNull { it.id == id }

    fun createPlaylist(name: String): Long = w.insert("playlists", null, ContentValues().apply { put("name", name) })
    fun renamePlaylist(id: Long, name: String) { w.execSQL("UPDATE playlists SET name=? WHERE id=? AND builtin=0", arrayOf<Any>(name, id)) }
    fun deletePlaylist(id: Long) { w.delete("playlists", "id=? AND builtin=0", arrayOf(id.toString())) }

    fun playlistEpisodes(id: Long) = eps(
        "SELECT $epCols JOIN playlist_items i ON i.episode_id=e.id WHERE i.playlist_id=? ORDER BY i.pos", id.toString())

    private fun itemIds(pl: Long): MutableList<Long> =
        r.rawQuery("SELECT episode_id FROM playlist_items WHERE playlist_id=? ORDER BY pos", arrayOf(pl.toString()))
            .use { c -> buildList { while (c.moveToNext()) add(c.getLong(0)) }.toMutableList() }

    private fun writeOrder(pl: Long, ids: List<Long>) {
        val db = w
        db.beginTransaction()
        try {
            db.delete("playlist_items", "playlist_id=?", arrayOf(pl.toString()))
            ids.forEachIndexed { i, e ->
                db.insert("playlist_items", null, ContentValues().apply { put("playlist_id", pl); put("episode_id", e); put("pos", i.toDouble()) })
            }
            db.setTransactionSuccessful()
        } finally { db.endTransaction() }
    }

    fun addToPlaylist(pl: Long, eps: List<Long>, front: Boolean = false) {
        val ids = itemIds(pl).apply { removeAll(eps.toSet()) }
        if (front) ids.addAll(0, eps) else ids.addAll(eps)
        writeOrder(pl, ids)
    }

    /** Put [ep] right after [after] (or at the front when [after] is not in the list). */
    fun insertAfter(pl: Long, ep: Long, after: Long?) {
        val ids = itemIds(pl).apply { remove(ep) }
        val i = if (after != null) ids.indexOf(after) else -1
        ids.add(if (i >= 0) i + 1 else 0, ep)
        writeOrder(pl, ids)
    }

    fun removeFromPlaylist(pl: Long, ep: Long) {
        w.delete("playlist_items", "playlist_id=? AND episode_id=?", arrayOf(pl.toString(), ep.toString()))
    }

    fun clearPlaylist(pl: Long) { w.delete("playlist_items", "playlist_id=?", arrayOf(pl.toString())) }

    fun move(pl: Long, ep: Long, delta: Int) {
        val ids = itemIds(pl)
        val i = ids.indexOf(ep)
        if (i < 0) return
        val j = (i + delta).coerceIn(0, ids.size - 1)
        if (i == j) return
        ids.add(j, ids.removeAt(i))
        writeOrder(pl, ids)
    }

    fun nextInPlaylist(pl: Long, after: Long?): Long? {
        val ids = itemIds(pl)
        if (ids.isEmpty()) return null
        if (after == null) return ids[0]
        val i = ids.indexOf(after)
        return if (i < 0) ids[0] else ids.getOrNull(i + 1)
    }

    fun contains(pl: Long, ep: Long) = itemIds(pl).contains(ep)
}
