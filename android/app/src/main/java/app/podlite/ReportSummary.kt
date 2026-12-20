package app.podlite

import java.time.Duration
import java.time.LocalDateTime
import java.time.format.DateTimeFormatter
import java.util.Locale

/**
 * Turns the session logs into a short plain-text summary that can be pasted into a chat.
 * Same rules as the Windows app's pc/podlite/core/report_summary.py; keep the two in step.
 *
 * It finds every time playback stopped while something was playing and didn't come back by itself
 * within a few minutes, times the log went silent mid-play (the app was frozen or killed), and retries
 * that were due but never ran, and shows the lines leading up to each one.
 */
object ReportSummary {
    private val LINE = Regex("""^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)(?:[.,]\d+)?\s+([A-Z]+)\s+(.*)$""")
    private val RETRY = Regex("""^retry \d+ in (\d+)s""")
    private val PARSE: DateTimeFormatter = DateTimeFormatter.ofPattern("yyyy-MM-dd HH:mm:ss", Locale.US)
    private val FULL: DateTimeFormatter = DateTimeFormatter.ofPattern("MM-dd HH:mm:ss", Locale.US)
    private val DAY: DateTimeFormatter = DateTimeFormatter.ofPattern("EEE MM-dd HH:mm:ss", Locale.US)
    private val SHORT: DateTimeFormatter = DateTimeFormatter.ofPattern("MM-dd HH:mm", Locale.US)
    private val HM: DateTimeFormatter = DateTimeFormatter.ofPattern("HH:mm", Locale.US)
    private val HMS: DateTimeFormatter = DateTimeFormatter.ofPattern("HH:mm:ss", Locale.US)

    private val RESUME_WINDOW: Duration = Duration.ofMinutes(3) // a stop that recovers within this is not reported
    private val SILENCE: Duration = Duration.ofMinutes(3)       // heartbeats come every minute while playing
    private const val MAX_INCIDENTS = 8
    private const val CONTEXT_BEFORE = 10
    private const val CONTEXT_AFTER = 4
    private const val MAX_LINE = 220

    /** A line that means playback stopped, or may have. */
    private val STOP_WORDS = listOf("isPlaying=false", "playWhenReady=false", "state IDLE", "state ENDED",
        "queue finished", "giving up", "player died", "player error", "service destroyed", "task removed",
        "CRASH", "Uncaught exception", "playback suppressed", "mpv connection lost")
    /** A line that is noise in a timeline. */
    private val QUIET_WORDS = listOf("daily charts", "feed ", "chart ", "saved #", "follow ", "tracks:")

    private val HINTS = listOf(
        "audio focus lost" to "another app or a call took the audio",
        "headphones unplugged" to "headphones or Bluetooth disconnected",
        "(user)" to "a pause from a button: the app, notification, headset or a Bluetooth device",
        "queue finished" to "nothing left to play",
        "giving up" to "the stream kept failing and retries ran out",
        "task removed" to "the app was swiped away",
        "service destroyed" to "the playback service was shut down",
        "CRASH" to "the app crashed",
        "playback suppressed" to "the system muted playback",
        "network lost" to "the network dropped",
        "Doze on" to "the phone went into deep sleep (Doze)",
        "low memory" to "the phone was low on memory",
        "fg=false" to "the playback service wasn't running in the foreground",
        "nothing to skip to" to "retries ran out with nothing queued",
    )

    /** One log line. Identity matters (the same line can appear in two lists), so it's a plain class. */
    class Entry(val ts: LocalDateTime, val level: Char, var msg: String)

    private class Incident(val at: LocalDateTime, val session: String, val ents: List<Entry>,
                           val idx: Int, val what: String)

    /** Log text -> entries. Continuation lines (stack traces) add their first line to the entry above. */
    fun parse(text: String): List<Entry> {
        val out = ArrayList<Entry>()
        var extra = 0
        for (raw in text.lineSequence()) {
            val m = LINE.find(raw)
            if (m != null) {
                val ts = try { LocalDateTime.parse(m.groupValues[1], PARSE) } catch (e: Exception) { continue }
                out += Entry(ts, m.groupValues[2][0], m.groupValues[3])
                extra = 0
            } else if (out.isNotEmpty() && raw.isNotBlank() && extra < 1) {
                out.last().msg += " | " + raw.trim()
                extra++
            }
        }
        return out
    }

    private fun isBeat(msg: String) = msg.startsWith("heartbeat")
    private fun beatPlaying(msg: String) = "playing=true" in msg || "paused=False" in msg
    private fun saysPlaying(msg: String) = (isBeat(msg) && beatPlaying(msg)) || msg.startsWith("isPlaying=true")
    private fun isStop(msg: String) =
        if (isBeat(msg)) !beatPlaying(msg) else msg == "exit" || STOP_WORDS.any { it in msg }

    private fun fmt(e: Entry) = "${FULL.format(e.ts)} ${e.level} ${e.msg.take(MAX_LINE)}"
    private fun secs(a: LocalDateTime, b: LocalDateTime) = Duration.between(a, b).seconds

    private fun hintFor(lines: List<Entry>): List<String> {
        val found = ArrayList<String>()
        for (e in lines) {
            for ((word, h) in HINTS) {
                if (word == "(user)" && !isStop(e.msg)) continue // "(user)" on a play line is no reason for a stop
                if (word in e.msg && h !in found) found += h
            }
        }
        return found
    }

    /** Timeline lines with runs of heartbeats folded into one line. */
    private fun compact(entries: List<Entry>): List<String> {
        val out = ArrayList<String>()
        val run = ArrayList<Entry>()
        fun flush() {
            if (run.isEmpty()) return
            if (run.size == 1) out += fmt(run[0]) else {
                val last = run.last()
                val state = if (beatPlaying(last.msg)) "playing" else "not playing"
                out += "${FULL.format(run[0].ts)} . ${run.size} heartbeats until ${HMS.format(last.ts)} " +
                        "($state); last: ${last.msg.take(120)}"
            }
            run.clear()
        }
        for (e in entries) {
            if (isBeat(e.msg)) run += e else {
                flush()
                if (QUIET_WORDS.none { it in e.msg } || e.level == 'W' || e.level == 'E') out += fmt(e)
            }
        }
        flush()
        return out
    }

    private fun findIncidents(sessions: List<Pair<String, List<Entry>>>): List<Incident> {
        val found = ArrayList<Incident>()
        sessions.forEachIndexed { si, (name, ents) ->
            var playing = false
            val live = si == sessions.size - 1 // the running session: its log just hasn't gone on yet
            for (i in ents.indices) {
                val e = ents[i]
                val ts = e.ts
                val msg = e.msg
                val nxt = ents.getOrNull(i + 1)
                if (saysPlaying(msg)) {
                    playing = true
                } else if (playing && isStop(msg)) {
                    // Did it start again on its own soon after?
                    val back = ents.drop(i + 1).takeWhile { Duration.between(ts, it.ts) <= RESUME_WINDOW }
                        .any { saysPlaying(it.msg) }
                    if (!back) {
                        found += Incident(ts, name, ents, i, "Playback stopped: ${msg.take(160)}")
                        playing = false
                    }
                }
                RETRY.find(msg)?.let { m ->
                    val due = m.groupValues[1].toLong()
                    val later = ents.drop(i + 1).firstOrNull { secs(ts, it.ts) > 1 }
                    if (later != null && secs(ts, later.ts) > due + 120) {
                        found += Incident(ts, name, ents, i, "A retry was due in ${due}s but nothing happened for " +
                                "${secs(ts, later.ts) / 60} min (${HM.format(ts)}–${HM.format(later.ts)}): " +
                                "the phone slept through the retry")
                    }
                }
                if (playing && nxt != null && Duration.between(ts, nxt.ts) > SILENCE) {
                    found += Incident(ts, name, ents, i, "Log went silent for ${secs(ts, nxt.ts) / 60} min while " +
                            "playing (${HM.format(ts)}–${HM.format(nxt.ts)}): the app was frozen or asleep")
                }
                if (playing && nxt == null && !live) {
                    val after = sessions.getOrNull(si + 1)?.second?.firstOrNull()?.ts
                    val whenNext = if (after != null) "; the app next started ${SHORT.format(after)}" else ""
                    found += Incident(ts, name, ents, i, "Log ends while playing (last line ${FULL.format(ts)})" +
                            "$whenNext: the app was killed or crashed without a trace")
                }
            }
        }
        found.sortBy { it.at }
        return found
    }

    /** [sessions]: (file name, log text), oldest first. */
    fun summarize(sessions: List<Pair<String, String>>, header: List<String>, note: String): String {
        val parsed = sessions.map { it.first to parse(it.second) }.filter { it.second.isNotEmpty() }
        val out = ArrayList<String>()
        out += "PodLite bug report — paste this to Claude"
        out += ""
        out += header
        out += ""
        out += "What happened (user): " + note.trim().ifEmpty { "(not given)" }
        out += ""

        val incidents = findIncidents(parsed)
        val all = parsed.flatMap { it.second }

        // ---- findings
        val findings = ArrayList<String>()
        val state = all.lastOrNull { "batteryOptimizationIgnored=" in it.msg }?.msg ?: ""
        if ("batteryOptimizationIgnored=false" in state)
            findings += "Battery optimization is ON for PodLite: Android may freeze it at night."
        if ("bgRestricted=true" in state) findings += "Background use is RESTRICTED for PodLite in Android settings."
        if ("powerSave=true" in state) findings += "Battery saver was on at some point."
        val exits = all.map { it.msg }.filter { it.startsWith("previous exit:") }.distinct()
        if (exits.isNotEmpty()) findings += "Android's record of how recent runs ended:\n    " +
                exits.takeLast(5).joinToString("\n    ") { it.take(MAX_LINE) }
        val counts = listOf(
            "player errors" to all.count { e -> listOf("player error", "play error", "player died").any { it in e.msg } },
            "retries" to all.count { it.msg.startsWith("retry") || "radio retry" in it.msg },
            "audio focus losses" to all.count { "audio focus lost" in it.msg },
            "headphone disconnects" to all.count { "headphones unplugged" in it.msg },
            "crashes" to all.count { "CRASH" in it.msg || "Uncaught" in it.msg },
        ).filter { it.second > 0 }
        if (counts.isNotEmpty())
            findings += "Across these logs: " + counts.joinToString(", ") { "${it.second} ${it.first}" } + "."
        if (incidents.isEmpty()) {
            findings += "No unexpected stop found in these logs. If it stopped, it may have been " +
                    "longer ago than the last few sessions."
        } else {
            val night = incidents.count { it.at.hour >= 22 || it.at.hour < 8 }
            findings += "${incidents.size} unexpected stop(s) found" +
                    (if (night > 0) ", $night between 22:00 and 08:00." else ".")
        }
        out += "== Findings"
        findings.forEach { out += "- $it" }

        // ---- incidents, newest first
        incidents.takeLast(MAX_INCIDENTS).reversed().forEachIndexed { n, x ->
            val ents = x.ents
            val i = x.idx
            val before = ents.subList(0, i).filter { !isBeat(it.msg) }.takeLast(CONTEXT_BEFORE)
            val lastBeat = ents.subList(0, i + 1).lastOrNull { isBeat(it.msg) }
            val ctx = (before + listOfNotNull(lastBeat, ents[i])).distinct().sortedBy { it.ts }
            val after = ents.subList(i + 1, minOf(ents.size, i + 1 + CONTEXT_AFTER))
            out += ""
            out += "== Stop ${n + 1}: ${DAY.format(x.at)} (${x.session})"
            out += x.what
            val hints = hintFor(ctx.takeLast(6))
            if (hints.isNotEmpty()) out += "Likely: " + hints.joinToString("; ")
            out += "Before:"
            ctx.forEach { out += "  " + fmt(it) }
            if (after.isNotEmpty()) {
                out += "After:"
                after.forEach { out += "  " + fmt(it) }
            }
        }

        // ---- recent timeline
        if (parsed.isNotEmpty()) {
            val (name, ents) = parsed.last()
            val tl = compact(ents).takeLast(40)
            out += ""
            out += "== Latest session $name (last ${tl.size} events)"
            tl.forEach { out += "  $it" }
            if (parsed.size > 1) {
                out += ""
                out += "== Earlier sessions"
                for ((n, es) in parsed.dropLast(1)) {
                    out += "  $n: ${SHORT.format(es.first().ts)} to ${SHORT.format(es.last().ts)}, ${es.size} lines, " +
                            "${es.count { isBeat(it.msg) }} heartbeats; last: ${es.last().msg.take(100)}"
                }
            }
        }
        return out.joinToString("\n")
    }
}
