package com.viberpit.android.push

import kotlinx.coroutines.launch
import org.unifiedpush.android.connector.FailedReason
import org.unifiedpush.android.connector.data.PushEndpoint
import org.unifiedpush.android.connector.data.PushMessage
import org.unifiedpush.android.connector.PushService as ConnectorPushService

/**
 * Receives what a server's distributor delivers. The UnifiedPush instance is the server origin
 * (see [PushRegistrar]). Nothing of a payload is logged: it can carry session text.
 */
fun interface PushMessageSink {
    /** [json] is the decrypted Web Push payload (`title`, `body`, `kind`, …) from [origin]. */
    fun deliver(origin: String, json: String)

    companion object {
        /** Set by the notification renderer (Plan 2 Task 5); until then a payload is dropped. */
        @Volatile var current: PushMessageSink = PushMessageSink { _, _ -> }
    }
}

/** The connector's push service (`org.unifiedpush.android.connector.PUSH_EVENT`, not exported). */
class PushService : ConnectorPushService() {
    private val registrar by lazy { PushRegistrar.forContext(this) }

    override fun onNewEndpoint(endpoint: PushEndpoint, instance: String) {
        val keys = endpoint.pubKeySet
        PushRegistrar.scope.launch { registrar.onNewEndpoint(instance, endpoint.url, keys?.pubKey, keys?.auth) }
    }

    override fun onMessage(message: PushMessage, instance: String) {
        // The server only sends RFC 8291 encrypted Web Push; anything the connector couldn't decrypt is not ours.
        if (!message.decrypted) return
        PushMessageSink.current.deliver(instance, message.content.decodeToString())
    }

    override fun onRegistrationFailed(reason: FailedReason, instance: String) {
        PushRegistrar.scope.launch { registrar.onRegistrationFailed(instance, reason) }
    }

    override fun onUnregistered(instance: String) {
        PushRegistrar.scope.launch { registrar.onUnregistered(instance) }
    }
}
