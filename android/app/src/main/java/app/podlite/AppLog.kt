package app.podlite

import android.app.ActivityManager
import android.app.ApplicationExitInfo
import android.content.Context
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.os.Build
import android.os.PowerManager
import java.io.File
import java.io.FileWriter
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.concurrent.Executors
import java.util.zip.ZipEntry
import java.util.zip.ZipOutputStream

/** One plain-text log file per app process, kept in files/logs. Writes happen on one background thread. */
object AppLog {
    private const val KEEP = 15
    private val io = Executors.newSingleThreadExecutor()
    private val ts = SimpleDateFormat("yyyy-MM-dd HH:mm:ss.SSS", Locale.US)
    private lateinit var dir: File
    lateinit var file: File
        private set

    fun init(ctx: Context) {
        dir = File(ctx.filesDir, "logs").apply { mkdirs() }
        dir.listFiles { f -> f.name.startsWith("session-") }?.sortedBy { it.name }?.dropLast(KEEP - 1)
            ?.forEach { it.delete() }
        file = File(dir, "session-" + SimpleDateFormat("yyyyMMdd-HHmmss", Locale.US).format(Date()) + ".log")
        i("PodLite ${BuildConfigLite.version(ctx)} start | Android ${Build.VERSION.RELEASE} (SDK ${Build.VERSION.SDK_INT}) | ${Build.MANUFACTURER} ${Build.MODEL}")
        logPreviousExits(ctx)
        val prev = Thread.getDefaultUncaughtExceptionHandler()
        Thread.setDefaultUncaughtExceptionHandler { t, e ->
            try {
                FileWriter(file, true).use { it.write("${ts.format(Date())} CRASH in ${t.name}: ${e.stackTraceToString()}\n") }
            } catch (_: Exception) {}
            prev?.uncaughtException(t, e)
        }
    }

    fun i(msg: String) = write("I", msg)
    fun w(msg: String) = write("W", msg)
    fun e(msg: String, t: Throwable? = null) = write("E", if (t != null) "$msg: ${t.stackTraceToString().take(3000)}" else msg)

    private fun write(level: String, msg: String) {
        if (!::file.isInitialized) return
        val line = "${ts.format(Date())} $level $msg\n"
        android.util.Log.println(if (level == "E") android.util.Log.ERROR else android.util.Log.INFO, "PodLite", msg)
        io.execute {
            try { FileWriter(file, true).use { it.write(line) } } catch (_: Exception) {}
        }
    }

    /** Why did the last runs end? (killed by system, low memory, crash, user swipe...) */
    private fun logPreviousExits(ctx: Context) {
        if (Build.VERSION.SDK_INT < 30) return
        try {
            val am = ctx.getSystemService(ActivityManager::class.java)
            val exits = am.getHistoricalProcessExitReasons(ctx.packageName, 0, 5)
            for (x in exits) {
                i("previous exit: ${Date(x.timestamp)} reason=${reasonName(x.reason)} importance=${x.importance} " +
                        "status=${x.status} pss=${x.pss}kB desc=${x.description}")
            }
        } catch (e: Exception) {
            w("exit info unavailable: $e")
        }
    }

    private fun reasonName(r: Int) = when (r) {
        ApplicationExitInfo.REASON_ANR -> "ANR"
        ApplicationExitInfo.REASON_CRASH -> "CRASH"
        ApplicationExitInfo.REASON_CRASH_NATIVE -> "CRASH_NATIVE"
        ApplicationExitInfo.REASON_EXCESSIVE_RESOURCE_USAGE -> "EXCESSIVE_RESOURCE_USAGE"
        ApplicationExitInfo.REASON_EXIT_SELF -> "EXIT_SELF"
        ApplicationExitInfo.REASON_FREEZER -> "FREEZER"
        ApplicationExitInfo.REASON_LOW_MEMORY -> "LOW_MEMORY"
        ApplicationExitInfo.REASON_OTHER -> "OTHER"
        ApplicationExitInfo.REASON_PERMISSION_CHANGE -> "PERMISSION_CHANGE"
        ApplicationExitInfo.REASON_SIGNALED -> "SIGNALED"
        ApplicationExitInfo.REASON_USER_REQUESTED -> "USER_REQUESTED (force stop / swipe)"
        ApplicationExitInfo.REASON_USER_STOPPED -> "USER_STOPPED"
        ApplicationExitInfo.REASON_DEPENDENCY_DIED -> "DEPENDENCY_DIED"
        ApplicationExitInfo.REASON_INITIALIZATION_FAILURE -> "INITIALIZATION_FAILURE"
        else -> "UNKNOWN($r)"
    }

    fun deviceState(ctx: Context): String {
        val sb = StringBuilder()
        try {
            val pm = ctx.getSystemService(PowerManager::class.java)
            sb.append("batteryOptimizationIgnored=${pm.isIgnoringBatteryOptimizations(ctx.packageName)} ")
            sb.append("powerSave=${pm.isPowerSaveMode} idle=${pm.isDeviceIdleMode} ")
            val cm = ctx.getSystemService(ConnectivityManager::class.java)
            val caps = cm.getNetworkCapabilities(cm.activeNetwork)
            sb.append("net=" + when {
                caps == null -> "none"
                caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) -> "wifi"
                caps.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR) -> "cellular"
                else -> "other"
            })
            if (Build.VERSION.SDK_INT >= 28) {
                val am = ctx.getSystemService(ActivityManager::class.java)
                sb.append(" bgRestricted=${am.isBackgroundRestricted}")
            }
        } catch (e: Exception) { sb.append("err=$e") }
        return sb.toString()
    }

    /** Zip recent logs + device info into cache/reports and return the file. */
    fun makeReport(ctx: Context, note: String): File {
        i("bug report requested: $note | ${deviceState(ctx)}")
        io.submit(Runnable {}).get() // flush pending writes
        val out = File(File(ctx.cacheDir, "reports").apply { mkdirs() },
            "PodLite-bug-report-" + SimpleDateFormat("yyyyMMdd-HHmm", Locale.US).format(Date()) + ".zip")
        val info = buildString {
            appendLine("PodLite ${BuildConfigLite.version(ctx)}")
            appendLine("Created: ${Date()}")
            appendLine("Device: ${Build.MANUFACTURER} ${Build.MODEL} (${Build.DEVICE})")
            appendLine("Android: ${Build.VERSION.RELEASE} SDK ${Build.VERSION.SDK_INT}")
            appendLine("State: ${deviceState(ctx)}")
            appendLine("Settings: ${Db.get(ctx).allSettings()}")
            appendLine("Podcasts: ${Db.get(ctx).podcasts().size}")
            appendLine()
            appendLine("User note: $note")
        }
        ZipOutputStream(out.outputStream()).use { z ->
            z.putNextEntry(ZipEntry("system-info.txt")); z.write(info.toByteArray()); z.closeEntry()
            dir.listFiles { f -> f.name.startsWith("session-") }?.sortedBy { it.name }?.takeLast(5)?.forEach { f ->
                z.putNextEntry(ZipEntry("logs/" + f.name)); f.inputStream().use { it.copyTo(z) }; z.closeEntry()
            }
        }
        return out
    }
}

object BuildConfigLite {
    fun version(ctx: Context): String = try {
        val p = ctx.packageManager.getPackageInfo(ctx.packageName, 0)
        "${p.versionName} (${if (Build.VERSION.SDK_INT >= 28) p.longVersionCode else @Suppress("DEPRECATION") p.versionCode.toLong()})"
    } catch (e: Exception) { "?" }
}
