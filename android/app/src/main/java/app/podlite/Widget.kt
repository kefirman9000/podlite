package app.podlite

import android.app.PendingIntent
import android.appwidget.AppWidgetManager
import android.appwidget.AppWidgetProvider
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.graphics.Color
import android.view.KeyEvent
import android.widget.RemoteViews
import androidx.media3.session.MediaButtonReceiver

/** Home-screen widget: title (opens the app), back 15s, play/pause, next. */
class PodWidget : AppWidgetProvider() {
    override fun onUpdate(ctx: Context, mgr: AppWidgetManager, ids: IntArray) = WidgetUi.push(ctx)
}

object WidgetUi {
    const val ACTION_NEXT = "app.podlite.NEXT"
    const val ACTION_BACK = "app.podlite.BACK"

    /** Redraw every placed widget from the current playback state (cheap; called on state changes only). */
    fun push(ctx: Context) {
        val mgr = AppWidgetManager.getInstance(ctx)
        val cn = ComponentName(ctx, PodWidget::class.java)
        if (mgr.getAppWidgetIds(cn).isEmpty()) return
        val s = PlaybackService.instance
        val p = s?.player
        var title = "PodLite"
        var sub = "Tap ▶ to resume"
        var playing = false
        if (p != null && p.mediaItemCount > 0) {
            title = p.mediaMetadata.title?.toString() ?: title
            sub = p.mediaMetadata.artist?.toString() ?: ""
            playing = p.playWhenReady
        } else {
            val db = Db.get(ctx)
            db.setting("last_episode").toLongOrNull()?.let { db.episode(it) }?.let { title = it.title; sub = it.podcastTitle }
        }
        val accent = try { Color.parseColor(Db.get(ctx).setting("accent")) } catch (e: Exception) { Color.GREEN }
        val v = RemoteViews(ctx.packageName, R.layout.widget).apply {
            setTextViewText(R.id.w_title, title)
            setTextViewText(R.id.w_sub, sub)
            setTextViewText(R.id.w_play, if (playing) "❚❚" else "▶")
            setTextColor(R.id.w_play, accent)
            setOnClickPendingIntent(R.id.w_text, PendingIntent.getActivity(ctx, 10,
                Intent(ctx, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK),
                PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT))
            // play/pause goes through Media3's media-button receiver, which can start playback from scratch
            setOnClickPendingIntent(R.id.w_play, PendingIntent.getBroadcast(ctx, 11,
                Intent(Intent.ACTION_MEDIA_BUTTON).setComponent(ComponentName(ctx, MediaButtonReceiver::class.java))
                    .putExtra(Intent.EXTRA_KEY_EVENT, KeyEvent(KeyEvent.ACTION_DOWN,
                        if (playing) KeyEvent.KEYCODE_MEDIA_PAUSE else KeyEvent.KEYCODE_MEDIA_PLAY)),
                PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT))
            setOnClickPendingIntent(R.id.w_next, PendingIntent.getService(ctx, 12,
                Intent(ctx, PlaybackService::class.java).setAction(ACTION_NEXT), PendingIntent.FLAG_IMMUTABLE))
            setOnClickPendingIntent(R.id.w_back, PendingIntent.getService(ctx, 13,
                Intent(ctx, PlaybackService::class.java).setAction(ACTION_BACK), PendingIntent.FLAG_IMMUTABLE))
        }
        mgr.updateAppWidget(cn, v)
    }
}
