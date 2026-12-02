package com.viberpit.android.web

import com.viberpit.android.server.ServerUrl

/** What [WebHostActivity] does at launch with the stored active origin. */
sealed interface HostStartup {
    data class Open(val origin: String) : HostStartup

    /** No usable server. [clearActive] must be set when a stored origin is being rejected, or
     *  the picker would see it as active and relaunch the host forever. */
    data class Pick(val clearActive: Boolean) : HostStartup

    companion object {
        fun decide(storedOrigin: String?, debug: Boolean): HostStartup {
            if (storedOrigin == null) return Pick(clearActive = false)
            val blessed = ServerUrl.normalize(storedOrigin, debug).getOrNull()
                ?: return Pick(clearActive = true)
            return Open(blessed)
        }
    }
}
