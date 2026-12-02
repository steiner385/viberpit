package com.viberpit.android

import android.app.Application
import com.viberpit.android.push.Channels
import com.viberpit.android.push.NotificationRenderer

/** Process start: the notification channels exist and pushes render, whichever component woke the app. */
class ViberPitApplication : Application() {
    override fun onCreate() {
        super.onCreate()
        Channels.ensure(this)
        NotificationRenderer.install(this)
    }
}
