package app.podlite

import android.app.Application
import java.util.concurrent.Executors

class App : Application() {
    override fun onCreate() {
        super.onCreate()
        AppLog.init(this)
    }

    companion object {
        /** Small shared pool for network and disk work. */
        val bg = Executors.newFixedThreadPool(3)
    }
}
