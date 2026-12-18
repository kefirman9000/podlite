package app.podlite

import java.util.Calendar

/**
 * Night Owl schedule: switch Night Owl mode on and off at set times.
 * It only acts when its window starts or ends, so switching Night Owl by hand in between sticks
 * until the next start or end time. Same rules and setting names as the Windows app (core/schedule.py).
 */
object NightOwlSchedule {
    /** "22:00" / "7:30" / "0700" -> minutes after midnight, or null. */
    fun parse(text: String): Int? {
        var t = text.trim().replace('.', ':')
        if (':' !in t && t.all { it.isDigit() } && t.length in 3..4) t = t.dropLast(2) + ":" + t.takeLast(2)
        val parts = t.split(':')
        if (parts.size != 2) return null
        val h = parts[0].toIntOrNull() ?: return null
        val m = parts[1].toIntOrNull() ?: return null
        return if (h in 0..23 && m in 0..59) h * 60 + m else null
    }

    fun fmt(min: Int) = "%d:%02d".format(min / 60, min % 60)

    fun inWindow(now: Int, start: Int, end: Int) = when {
        start == end -> false
        start < end -> now in start until end
        else -> now >= start || now < end // crosses midnight, e.g. 22:00-07:00
    }

    /** Call every minute or so. Returns true if it changed the night_owl setting. */
    fun apply(db: Db): Boolean {
        if (db.setting("night_owl_auto") != "1") return false
        val start = parse(db.setting("night_owl_from")) ?: return false
        val end = parse(db.setting("night_owl_to")) ?: return false
        val cal = Calendar.getInstance()
        val now = cal.get(Calendar.HOUR_OF_DAY) * 60 + cal.get(Calendar.MINUTE)
        val want = if (inWindow(now, start, end)) "1" else "0"
        if (db.setting("night_owl_sched_state") == want) return false // no start/end crossed since last check
        db.setSetting("night_owl_sched_state", want)
        if ((db.setting("night_owl").ifEmpty { "0" }) == want) return false
        db.setSetting("night_owl", want)
        AppLog.i("Night Owl schedule: turned ${if (want == "1") "on" else "off"}")
        return true
    }
}
