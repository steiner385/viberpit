package com.viberpit.android.push

import android.app.Activity
import android.content.Context
import kotlinx.coroutines.suspendCancellableCoroutine
import org.unifiedpush.android.connector.UnifiedPush
import org.unifiedpush.android.connector.data.ResolvedDistributor
import kotlin.coroutines.resume

/** The slice of the UnifiedPush connector [PushRegistrar] uses; tests inject a fake. */
interface PushConnector {
    /** Whether any UnifiedPush distributor app is installed. Cheap; never shows UI. */
    fun hasDistributor(): Boolean

    /** Makes sure a distributor is saved (may show the OS picker from an activity). False = none chosen. */
    suspend fun selectDistributor(): Boolean

    /** Asks the distributor for an endpoint; it arrives in [PushService.onNewEndpoint]. Throws [IllegalArgumentException] on a malformed VAPID key. */
    fun register(instance: String, vapid: String)

    fun unregister(instance: String)
}

/**
 * [PushConnector] over `org.unifiedpush.android:connector` 3.3.6. With an [Activity] the
 * distributor choice may show the OS picker (`tryUseCurrentOrDefaultDistributor`); from a service
 * it only takes a saved or unambiguous default distributor.
 */
class UnifiedPushConnector(private val context: Context) : PushConnector {
    override fun hasDistributor(): Boolean =
        UnifiedPush.getDistributors(context).any { it != context.packageName }

    override suspend fun selectDistributor(): Boolean {
        val activity = context as? Activity
        if (activity != null) {
            return suspendCancellableCoroutine { cont ->
                UnifiedPush.tryUseCurrentOrDefaultDistributor(activity) { ok -> if (cont.isActive) cont.resume(ok) }
            }
        }
        if (UnifiedPush.getAckDistributor(context) != null) return true
        return when (val resolved = UnifiedPush.resolveDefaultDistributor(context)) {
            is ResolvedDistributor.Found -> {
                UnifiedPush.saveDistributor(context, resolved.packageName)
                true
            }
            else -> false
        }
    }

    override fun register(instance: String, vapid: String) {
        try {
            UnifiedPush.register(context, instance, messageForDistributor = "ViberPit $instance", vapid = vapid)
        } catch (e: UnifiedPush.VapidNotValidException) {
            throw IllegalArgumentException("invalid VAPID key", e)
        }
    }

    override fun unregister(instance: String) {
        UnifiedPush.unregister(context, instance)
    }
}
