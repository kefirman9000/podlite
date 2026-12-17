package app.podlite

import android.text.Html
import android.util.Xml
import org.json.JSONObject
import org.xmlpull.v1.XmlPullParser
import java.io.ByteArrayInputStream
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL
import java.text.SimpleDateFormat
import java.util.Locale
import java.util.zip.GZIPInputStream

class NotModified : Exception()

object Net {
    const val UA = "PodLite/0.2 (Android; lightweight podcast player)"

    data class Resp(val body: ByteArray, val etag: String, val lastModified: String)

    fun fetch(url: String, etag: String = "", lastModified: String = "", maxBytes: Int = 30_000_000): Resp {
        var u = url
        for (hop in 0 until 6) { // follow redirects, including http <-> https
            val c = URL(u).openConnection() as HttpURLConnection
            c.instanceFollowRedirects = false
            c.connectTimeout = 20_000
            c.readTimeout = 30_000
            c.setRequestProperty("User-Agent", UA)
            c.setRequestProperty("Accept-Encoding", "gzip")
            if (etag.isNotEmpty()) c.setRequestProperty("If-None-Match", etag)
            if (lastModified.isNotEmpty()) c.setRequestProperty("If-Modified-Since", lastModified)
            try {
                val code = c.responseCode
                if (code in 300..399 && code != 304) {
                    u = URL(URL(u), c.getHeaderField("Location") ?: throw IOException("redirect without location")).toString()
                    continue
                }
                if (code == 304) throw NotModified()
                if (code !in 200..299) throw IOException("HTTP $code for $u")
                var input = c.inputStream
                if ("gzip".equals(c.contentEncoding, true)) input = GZIPInputStream(input)
                val body = input.use { s ->
                    val buf = java.io.ByteArrayOutputStream()
                    val chunk = ByteArray(16384)
                    while (true) {
                        val n = s.read(chunk)
                        if (n < 0) break
                        buf.write(chunk, 0, n)
                        if (buf.size() > maxBytes) throw IOException("response too large")
                    }
                    buf.toByteArray()
                }
                return Resp(body, c.getHeaderField("ETag") ?: "", c.getHeaderField("Last-Modified") ?: "")
            } finally { c.disconnect() }
        }
        throw IOException("too many redirects")
    }

    fun json(url: String) = JSONObject(String(fetch(url).body, Charsets.UTF_8))
}

data class FeedEpisode(val guid: String, val title: String, val pubTs: Long, val duration: Long,
                       val audioUrl: String, val description: String)

data class Feed(val title: String, val author: String, val description: String, val genres: String,
                val episodes: List<FeedEpisode>)

object Feeds {
    private const val ITUNES = "http://www.itunes.com/dtds/podcast-1.0.dtd"
    private val AUDIO_EXT = Regex("\\.(mp3|m4a|aac|ogg|opus|mp4|m4b)(\\?|$)", RegexOption.IGNORE_CASE)

    fun htmlToText(s: String, limit: Int = 20000): String {
        if (s.isBlank()) return ""
        val t = if (s.contains('<') || s.contains('&')) Html.fromHtml(s, Html.FROM_HTML_MODE_COMPACT).toString() else s
        return t.replace(Regex("[ \\t\\x0B\\f\\r]+"), " ").replace(Regex("\\n\\s*\\n+"), "\n\n").trim().take(limit)
    }

    fun parseDuration(s: String): Long {
        val t = s.trim()
        if (t.isEmpty()) return 0
        return try {
            if (t.contains(':')) t.split(':').fold(0.0) { acc, p -> acc * 60 + p.toDouble() }.toLong()
            else t.toDouble().toLong()
        } catch (e: NumberFormatException) { 0 }
    }

    private val dateFormats = listOf(
        "EEE, dd MMM yyyy HH:mm:ss Z", "EEE, d MMM yyyy HH:mm:ss Z", "EEE, dd MMM yyyy HH:mm:ss zzz",
        "EEE, d MMM yyyy HH:mm:ss zzz", "dd MMM yyyy HH:mm:ss Z", "EEE, dd MMM yyyy HH:mm Z",
        "yyyy-MM-dd'T'HH:mm:ssXXX", "yyyy-MM-dd'T'HH:mm:ss'Z'", "yyyy-MM-dd",
    )

    fun parseDate(s: String): Long {
        val t = s.trim()
        if (t.isEmpty()) return 0
        for (f in dateFormats) {
            try { return SimpleDateFormat(f, Locale.US).parse(t)?.time ?: continue } catch (_: Exception) {}
        }
        return 0
    }

    fun parse(bytes: ByteArray): Feed {
        val p = Xml.newPullParser()
        p.setFeature(XmlPullParser.FEATURE_PROCESS_NAMESPACES, true)
        p.setInput(ByteArrayInputStream(bytes), null)
        var title = ""; var author = ""; var desc = ""
        val cats = mutableListOf<String>()
        val eps = mutableListOf<FeedEpisode>()
        var inItem = false
        var depthChannel = -1
        // per-item
        var iTitle = ""; var iGuid = ""; var iDate = ""; var iDur = ""; var iUrl = ""; var iDesc = ""; var iContent = ""; var iLink = ""
        var ev = p.eventType
        while (ev != XmlPullParser.END_DOCUMENT) {
            if (ev == XmlPullParser.START_TAG) {
                val name = p.name
                val ns = p.namespace ?: ""
                when {
                    name == "channel" -> depthChannel = p.depth
                    name == "item" || name == "entry" -> {
                        inItem = true
                        iTitle = ""; iGuid = ""; iDate = ""; iDur = ""; iUrl = ""; iDesc = ""; iContent = ""; iLink = ""
                    }
                    inItem -> when {
                        name == "enclosure" -> if (iUrl.isEmpty()) iUrl = p.getAttributeValue(null, "url") ?: ""
                        name == "content" && ns.contains("search.yahoo.com/mrss") ->
                            if (iUrl.isEmpty()) iUrl = p.getAttributeValue(null, "url") ?: ""
                        name == "link" && p.getAttributeValue(null, "rel") == "enclosure" ->
                            if (iUrl.isEmpty()) iUrl = p.getAttributeValue(null, "href") ?: ""
                        name == "title" && (ns.isEmpty() || ns.contains("Atom")) -> iTitle = text(p)
                        name == "guid" || (name == "id" && ns.contains("Atom")) -> iGuid = text(p)
                        name == "pubDate" || name == "published" -> iDate = text(p)
                        name == "duration" && ns == ITUNES -> iDur = text(p)
                        name == "encoded" -> iContent = text(p)
                        (name == "description" && ns.isEmpty()) || name == "summary" -> { val t = text(p); if (iDesc.isEmpty()) iDesc = t }
                        name == "link" && ns.isEmpty() -> iLink = text(p)
                    }
                    p.depth == depthChannel + 1 || (ns == ITUNES && name == "category") -> when {
                        name == "title" && ns.isEmpty() && title.isEmpty() -> title = text(p)
                        name == "author" && ns == ITUNES -> author = text(p)
                        name == "description" && ns.isEmpty() -> desc = text(p)
                        name == "summary" && ns == ITUNES && desc.isEmpty() -> desc = text(p)
                        name == "category" && ns == ITUNES -> p.getAttributeValue(null, "text")?.let { cats += ":$it" }
                    }
                }
            } else if (ev == XmlPullParser.END_TAG && (p.name == "item" || p.name == "entry") && inItem) {
                inItem = false
                if (iUrl.isEmpty() && AUDIO_EXT.containsMatchIn(iLink)) iUrl = iLink
                if (iUrl.isNotEmpty()) {
                    val t = Html.fromHtml(iTitle, Html.FROM_HTML_MODE_COMPACT).toString().trim().ifEmpty { "(untitled)" }
                    eps += FeedEpisode(iGuid.ifEmpty { iUrl }, t, parseDate(iDate), parseDuration(iDur), iUrl.trim(),
                        htmlToText(iContent.ifEmpty { iDesc }))
                }
            }
            ev = p.next()
        }
        if (title.isEmpty() && eps.isEmpty()) throw IOException("not a podcast feed")
        return Feed(Html.fromHtml(title, Html.FROM_HTML_MODE_COMPACT).toString().trim(), author,
            htmlToText(desc, 4000), cats.distinct().joinToString("|"), eps.sortedByDescending { it.pubTs })
    }

    private fun text(p: XmlPullParser): String {
        val sb = StringBuilder()
        var depth = 1
        while (depth > 0) {
            when (p.next()) {
                XmlPullParser.TEXT, XmlPullParser.CDSECT -> sb.append(p.text)
                XmlPullParser.START_TAG -> depth++
                XmlPullParser.END_TAG -> depth--
                XmlPullParser.END_DOCUMENT -> break
            }
        }
        return sb.toString().trim()
    }

    /** Returns null when the server says nothing changed. */
    fun download(url: String, etag: String, lastModified: String): Triple<Feed, String, String>? = try {
        val r = Net.fetch(url, etag, lastModified)
        Triple(parse(r.body), r.etag, r.lastModified)
    } catch (e: NotModified) { null }
}
