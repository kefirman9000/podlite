package app.podlite

import android.content.Context
import android.graphics.Canvas
import android.graphics.Paint
import android.graphics.RectF
import android.media.AudioFormat
import android.view.View
import androidx.annotation.OptIn
import androidx.media3.common.util.UnstableApi
import androidx.media3.exoplayer.audio.TeeAudioProcessor
import java.nio.ByteBuffer
import java.nio.ByteOrder
import kotlin.math.cos
import kotlin.math.log10
import kotlin.math.sin
import kotlin.math.sqrt

/**
 * Audio levels for the visualizer, taken from the decoded PCM on its way to the speaker.
 * Does nothing unless [active] (visualizer on AND app on screen) — zero cost overnight.
 */
@OptIn(UnstableApi::class)
object Viz : TeeAudioProcessor.AudioBufferSink {
    @Volatile var active = false
    @Volatile var left = 0f
    @Volatile var right = 0f
    private var channels = 2
    private var pcm16 = true

    override fun flush(sampleRateHz: Int, channelCount: Int, encoding: Int) {
        channels = channelCount.coerceAtLeast(1)
        pcm16 = encoding == AudioFormat.ENCODING_PCM_16BIT
    }

    override fun handleBuffer(buffer: ByteBuffer) {
        if (!active || !pcm16) return
        val b = buffer.duplicate().order(ByteOrder.LITTLE_ENDIAN)
        val frames = b.remaining() / (2 * channels)
        if (frames <= 0) return
        var sl = 0.0; var sr = 0.0; var n = 0
        var f = 0
        while (f < frames) {                       // every 4th frame is plenty
            val base = b.position() + f * 2 * channels
            val l = b.getShort(base) / 32768.0
            val r = if (channels > 1) b.getShort(base + 2) / 32768.0 else l
            sl += l * l; sr += r * r; n++
            f += 4
        }
        left = norm(sqrt(sl / n)); right = norm(sqrt(sr / n))
    }

    private fun norm(rms: Double): Float {
        val db = if (rms > 1e-6) 20 * log10(rms) else -90.0
        return ((db + 50) / 50).toFloat().coerceIn(0f, 1f)
    }
}

/** Small bar visualizer. Redraws only while playing and visible. */
class VizView(ctx: Context, color: Int, private val isPlaying: () -> Boolean) : View(ctx) {
    private val bars = 32
    private val vals = FloatArray(bars)
    private val paint = Paint(Paint.ANTI_ALIAS_FLAG).apply { this.color = color }
    private val rect = RectF()
    private var phase = 0f
    private val rnd = java.util.Random(7)

    override fun onDraw(c: Canvas) {
        val playing = isPlaying() && Viz.active
        if (playing) {
            phase += 0.35f
            for (i in 0 until bars) {
                val x = i / (bars - 1f)
                val side = Viz.left * (1 - x) + Viz.right * x
                val wave = 0.55f + 0.45f * sin(phase + i * 0.7f) * cos(phase * 0.37f + i * 0.23f)
                val t = (side * wave * (0.75f + 0.5f * rnd.nextFloat())).coerceAtLeast(0.03f)
                vals[i] = if (t > vals[i]) t else vals[i] * 0.82f + t * 0.18f
            }
        } else for (i in 0 until bars) vals[i] *= 0.8f
        val bw = width / bars.toFloat()
        val h = height.toFloat()
        for (i in 0 until bars) {
            val bh = (vals[i] * h).coerceIn(2f, h)
            rect.set(i * bw + 1.5f, h - bh, (i + 1) * bw - 1.5f, h)
            c.drawRoundRect(rect, 2f, 2f, paint)
        }
        if (playing || vals.any { it > 0.02f }) postInvalidateDelayed(33) else postInvalidateDelayed(500)
    }

    fun setColor(c: Int) { paint.color = c; invalidate() }
}
