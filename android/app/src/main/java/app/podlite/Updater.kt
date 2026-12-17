package app.podlite

import android.content.Context
import android.content.Intent
import android.os.Build
import androidx.core.content.FileProvider
import java.io.File

/** Checks GitHub Releases for a newer build and installs its APK. */
object Updater {
    private const val API = "https://api.github.com/repos/kefirman9000/podlite/releases/latest"

    data class Update(val build: Long, val apkUrl: String, val page: String)

    fun currentBuild(ctx: Context): Long = try {
        val p = ctx.packageManager.getPackageInfo(ctx.packageName, 0)
        if (Build.VERSION.SDK_INT >= 28) p.longVersionCode else @Suppress("DEPRECATION") p.versionCode.toLong()
    } catch (e: Exception) { 0L }

    /** Network call — run off the main thread. Returns null when up to date. */
    fun check(ctx: Context): Update? {
        val o = Net.json(API)
        val build = o.optString("tag_name").removePrefix("build-").toLongOrNull() ?: return null
        val assets = o.optJSONArray("assets") ?: return null
        var url = ""
        for (i in 0 until assets.length()) {
            val a = assets.getJSONObject(i)
            if (a.optString("name").endsWith(".apk")) url = a.optString("browser_download_url")
        }
        if (url.isEmpty() || build <= currentBuild(ctx)) return null
        return Update(build, url, o.optString("html_url"))
    }

    /** Network call — run off the main thread. */
    fun download(ctx: Context, u: Update): File {
        val dir = File(ctx.cacheDir, "updates").apply { mkdirs() }
        dir.listFiles()?.forEach { it.delete() }
        val f = File(dir, "PodLite-${u.build}.apk")
        f.writeBytes(Net.fetch(u.apkUrl, maxBytes = 80_000_000).body)
        AppLog.i("downloaded update build ${u.build} (${f.length() / 1024} KB)")
        return f
    }

    fun installIntent(ctx: Context, f: File): Intent =
        Intent(Intent.ACTION_VIEW).apply {
            setDataAndType(FileProvider.getUriForFile(ctx, "app.podlite.files", f),
                "application/vnd.android.package-archive")
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
        }
}
