package app.podlite

import android.content.Context
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.net.URLEncoder

data class DirItem(
    val itunesId: String, val title: String, val author: String, val feedUrl: String,
    val genre: String, val genres: String, val episodes: Int, var why: String = "", var score: Double = 0.0,
) {
    fun toJson() = JSONObject().put("i", itunesId).put("t", title).put("a", author).put("f", feedUrl)
        .put("g", genre).put("gs", genres).put("n", episodes)

    companion object {
        fun fromJson(o: JSONObject) = DirItem(o.optString("i"), o.optString("t"), o.optString("a"), o.optString("f"),
            o.optString("g"), o.optString("gs"), o.optInt("n"))
    }
}

/** Apple's free public podcast directory: search, lookup, charts. No API key needed. */
object Directory {
    private const val ROOT_GENRE = "26"

    val GENRES = listOf(
        "" to "All podcasts", "1301" to "Arts", "1321" to "Business", "1303" to "Comedy", "1304" to "Education",
        "1483" to "Fiction", "1511" to "Government", "1512" to "Health & Fitness", "1487" to "History",
        "1305" to "Kids & Family", "1502" to "Leisure", "1310" to "Music", "1489" to "News",
        "1314" to "Religion & Spirituality", "1533" to "Science", "1324" to "Society & Culture",
        "1545" to "Sports", "1318" to "Technology", "1488" to "True Crime", "1309" to "TV & Film",
    )

    private fun enc(s: String) = URLEncoder.encode(s, "UTF-8")

    private fun item(r: JSONObject): DirItem? {
        val feed = r.optString("feedUrl")
        if (feed.isEmpty()) return null
        val ids = r.optJSONArray("genreIds") ?: JSONArray()
        val names = r.optJSONArray("genres") ?: JSONArray()
        val pairs = (0 until minOf(ids.length(), names.length()))
            .map { ids.optString(it) to names.optString(it) }
            .filter { it.first != ROOT_GENRE && it.second != "Podcasts" }
            .joinToString("|") { "${it.first}:${it.second}" }
        return DirItem(r.optLong("collectionId").toString(), r.optString("collectionName"), r.optString("artistName"),
            feed, r.optString("primaryGenreName"), pairs, r.optInt("trackCount"))
    }

    private fun results(o: JSONObject): List<DirItem> {
        val a = o.optJSONArray("results") ?: return emptyList()
        return (0 until a.length()).mapNotNull { item(a.getJSONObject(it)) }
    }

    fun search(term: String, country: String, limit: Int = 50) = results(Net.json(
        "https://itunes.apple.com/search?media=podcast&entity=podcast&limit=$limit&country=${enc(country)}&term=${enc(term)}"))

    fun lookup(ids: List<String>, country: String): List<DirItem> =
        ids.filter { it.isNotEmpty() }.chunked(150).flatMap {
            results(Net.json("https://itunes.apple.com/lookup?entity=podcast&country=${enc(country)}&id=${it.joinToString(",")}"))
        }

    fun top(country: String, genreId: String, n: Int = 50): List<DirItem> {
        val g = if (genreId.isEmpty()) "" else "/genre=$genreId"
        val o = Net.json("https://itunes.apple.com/${enc(country)}/rss/toppodcasts/limit=$n$g/json")
        val feed = o.optJSONObject("feed") ?: return emptyList()
        val entries = feed.optJSONArray("entry") ?: feed.optJSONObject("entry")?.let { JSONArray().put(it) } ?: JSONArray()
        val ids = (0 until entries.length()).mapNotNull {
            entries.getJSONObject(it).optJSONObject("id")?.optJSONObject("attributes")?.optString("im:id")
        }
        val order = ids.withIndex().associate { it.value to it.index }
        return lookup(ids, country).sortedBy { order[it.itunesId] ?: Int.MAX_VALUE }
    }

    private fun genrePairs(field: String) = field.split("|").mapNotNull {
        val i = it.indexOf(':')
        if (i < 0) null else it.substring(0, i) to it.substring(i + 1)
    }.filter { it.first != ROOT_GENRE && it.second.isNotEmpty() }

    /** Top shows from the genres you follow most; shows in several of your genres rank higher. */
    fun suggestions(followed: List<Podcast>, country: String, charts: ChartCache): List<DirItem> {
        val counts = HashMap<String, Int>()
        val names = HashMap<String, String>()
        for (p in followed) for ((id, name) in genrePairs(p.genres)) {
            val key = id.ifEmpty { name }
            counts[key] = (counts[key] ?: 0) + 1
            names[key] = name
        }
        val feeds = followed.map { it.feedUrl }.toSet()
        val itunes = followed.map { it.itunesId }.filter { it.isNotEmpty() }.toSet()
        val scored = LinkedHashMap<String, DirItem>()
        fun add(list: List<DirItem>, why: String, weight: Double) {
            list.forEachIndexed { rank, r ->
                if (r.feedUrl in feeds || r.itunesId in itunes) return@forEachIndexed
                val s = weight * (1.0 - rank.toDouble() / (list.size + 1))
                val cur = scored[r.feedUrl]
                if (cur != null) { cur.score += s; if (!cur.why.contains(why)) cur.why += ", $why" }
                else scored[r.feedUrl] = r.copy(why = why, score = s)
            }
        }
        var lastErr: Exception? = null
        for ((key, c) in counts.entries.sortedByDescending { it.value }.take(4)) {
            val name = names[key] ?: continue
            try {
                val list = if (key.all { it.isDigit() }) charts.get(country, key).first else search(name, country, 25)
                add(list.take(30), "Top in $name", c.toDouble())
            } catch (e: Exception) {
                lastErr = e
                try { add(search(name, country, 25), "Top in $name", c.toDouble()) } catch (e2: Exception) { lastErr = e2 }
            }
        }
        if (scored.isEmpty()) {
            try { add(charts.get(country, "").first, "Top podcasts", 1.0) } catch (e: Exception) { lastErr = e }
        }
        lastErr?.let { if (scored.isEmpty()) throw it }
        return scored.values.sortedByDescending { it.score }.take(100)
    }
}

/** Per-genre top charts cached as JSON files and refreshed once a day. */
class ChartCache(ctx: Context) {
    private val dir = File(ctx.filesDir, "charts").apply { mkdirs() }
    private val maxAge = 24 * 3600 * 1000L

    private fun file(country: String, gid: String) = File(dir, "${country}_${gid.ifEmpty { "all" }}.json")

    fun cached(country: String, gid: String): Pair<List<DirItem>, Long>? = try {
        val o = JSONObject(file(country, gid).readText())
        val a = o.getJSONArray("r")
        (0 until a.length()).map { DirItem.fromJson(a.getJSONObject(it)) } to o.getLong("ts")
    } catch (e: Exception) { null }

    fun isStale(country: String, gid: String) =
        (cached(country, gid)?.second ?: 0L) < System.currentTimeMillis() - maxAge

    fun fetch(country: String, gid: String): List<DirItem> {
        val list = Directory.top(country, gid, 50)
        val a = JSONArray().apply { list.forEach { put(it.toJson()) } }
        val tmp = File(dir, "tmp-${System.nanoTime()}")
        tmp.writeText(JSONObject().put("ts", System.currentTimeMillis()).put("r", a).toString())
        tmp.renameTo(file(country, gid))
        return list
    }

    /** Fresh cache, else network, else stale cache. Call off the main thread. */
    fun get(country: String, gid: String, force: Boolean = false): Pair<List<DirItem>, Long> {
        val c = cached(country, gid)
        if (c != null && !force && c.second >= System.currentTimeMillis() - maxAge) return c
        return try { fetch(country, gid) to System.currentTimeMillis() } catch (e: Exception) { c ?: throw e }
    }

    /** Update every stale genre, politely, one at a time. */
    fun refreshAllStale(country: String): Int {
        var n = 0
        for ((gid, _) in Directory.GENRES) {
            if (!isStale(country, gid)) continue
            try { fetch(country, gid); n++; Thread.sleep(1500) } catch (e: Exception) { AppLog.w("chart $gid failed: $e") }
        }
        return n
    }
}
