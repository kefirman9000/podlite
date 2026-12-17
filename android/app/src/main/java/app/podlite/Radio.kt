package app.podlite

import org.json.JSONArray
import java.net.URLEncoder

data class Station(val uuid: String, val name: String, val url: String, val tags: String,
                   val country: String, val codec: String, val bitrate: Int)

/** Internet radio from the free, community-run Radio Browser directory (no key). */
object Radio {
    private val servers = listOf("https://all.api.radio-browser.info", "https://de1.api.radio-browser.info",
        "https://nl1.api.radio-browser.info", "https://fi1.api.radio-browser.info")
    val TAGS = listOf("Popular", "Favorites", "news", "talk", "pop", "rock", "jazz", "classical", "electronic",
        "hip hop", "country", "chillout", "lofi", "ambient", "80s", "oldies", "dance", "sports", "comedy", "christian")

    private fun enc(s: String) = URLEncoder.encode(s, "UTF-8")

    private fun get(path: String): JSONArray {
        var last: Exception? = null
        for (b in servers) {
            try { return JSONArray(String(Net.fetch(b + path).body, Charsets.UTF_8)) } catch (e: Exception) { last = e }
        }
        throw last ?: java.io.IOException("radio directory unavailable")
    }

    private fun list(a: JSONArray): List<Station> {
        val seen = HashSet<String>()
        return (0 until a.length()).mapNotNull {
            val o = a.getJSONObject(it)
            val url = o.optString("url_resolved").ifEmpty { o.optString("url") }
            val id = o.optString("stationuuid")
            if (url.isEmpty() || !seen.add(id)) null
            else Station(id, o.optString("name").trim().ifEmpty { "(unnamed)" }, url,
                o.optString("tags").split(",").filter { t -> t.isNotBlank() }.take(4).joinToString(", "),
                o.optString("countrycode"), o.optString("codec"), o.optInt("bitrate"))
        }
    }

    private const val Q = "hidebroken=true&order=clickcount&reverse=true&limit=100"

    fun top() = list(get("/json/stations/topclick/100?hidebroken=true"))
    fun byTag(tag: String) = list(get("/json/stations/search?$Q&tag=${enc(tag)}"))
    fun search(text: String): List<Station> {
        val a = list(get("/json/stations/search?$Q&name=${enc(text)}"))
        return if (a.size >= 20) a else (a + list(get("/json/stations/search?$Q&tag=${enc(text)}"))).distinctBy { it.uuid }
    }

    /** Radio Browser asks apps to report plays. */
    fun click(uuid: String) = App.bg.execute { try { get("/json/url/$uuid") } catch (_: Exception) {} }
}
