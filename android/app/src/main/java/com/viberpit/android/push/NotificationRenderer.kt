package com.viberpit.android.push

import android.app.Notification
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
import androidx.core.app.NotificationCompat
import androidx.core.app.Person
import androidx.core.app.RemoteInput
import com.viberpit.android.R
import com.viberpit.android.web.WebHostActivity
import com.viberpit.android.widget.WidgetWork
import kotlinx.coroutines.launch

/**
 * Shows a push as a native notification on its kind's [Channel]. The notification is keyed by
 * its `tag` (notify tag + [idFor]), so a later push with the same tag replaces it and a `clear`
 * cancels it. Tapping opens [WebHostActivity] at the payload's `url` on the server it came from.
 *
 * [sdkInt] is injectable so the API 28–30 branch is testable on a newer Robolectric SDK.
 */
class NotificationRenderer(
    context: Context,
    private val sdkInt: Int = Build.VERSION.SDK_INT,
    private val targets: ReplyTargets = ReplyTargets(context),
) {
    private val context = context.applicationContext
    private val manager = this.context.getSystemService(NotificationManager::class.java)

    fun render(origin: String, payload: PushPayload) {
        val tag = payload.tag ?: GENERIC_TAG
        if (payload.isClear) {
            manager.cancel(tag, idFor(tag))
            return
        }
        Channels.ensure(context)
        manager.notify(tag, idFor(tag), build(origin, payload, tag))
    }

    /** Replaces the action's notification with its outcome; a success disappears after 4 s. */
    fun showOutcome(request: ActionRequest, outcome: ActionOutcome) {
        Channels.ensure(context)
        val builder = NotificationCompat.Builder(context, request.channel.id)
            .setSmallIcon(R.drawable.ic_notification)
            .setContentTitle(outcome.copy)
            .setContentIntent(openIntent(request.origin, request.url, request.tag))
            .setAutoCancel(true)
            .setSilent(true)
            .setGroup(groupKey(request.sessionId))
        if (outcome.success) builder.setTimeoutAfter(SUCCESS_TIMEOUT_MS)
        manager.notify(request.tag, idFor(request.tag), builder.build())
    }

    private fun build(origin: String, p: PushPayload, tag: String): Notification {
        val builder = NotificationCompat.Builder(context, Channels.forKind(p.kind).id)
            .setSmallIcon(R.drawable.ic_notification)
            .setContentTitle(p.title)
            .setContentText(p.body)
            .setContentIntent(openIntent(origin, p.url, tag))
            .setAutoCancel(true)
        p.sessionId?.let { builder.setGroup(groupKey(it)) }

        if (p.kind == PushPayload.NEEDS_INPUT) {
            // MessagingStyle: what Android Auto reads aloud and offers a reply for.
            val sender = Person.Builder().setName(p.title).build()
            builder.setStyle(
                NotificationCompat.MessagingStyle(Person.Builder().setName("You").build())
                    .addMessage(p.body.ifEmpty { p.title }, System.currentTimeMillis(), sender),
            )
            builder.setCategory(NotificationCompat.CATEGORY_MESSAGE)
            if (p.canReply) builder.addAction(replyAction(origin, p, tag))
        }

        if (p.canAnswerPermission) {
            val sessionId = p.sessionId!!
            val permId = p.permId!!
            // API 31+: the OS asks for an unlock before a dangerous Approve runs. Older phones
            // cannot, so a dangerous Approve opens the session instead of acting. Deny never asks.
            val approveIntent = if (p.dangerous && sdkInt < Build.VERSION_CODES.S) {
                openIntent(origin, p.url, tag)
            } else {
                broadcast(ActionReceiver.ACTION_APPROVE, origin, sessionId, permId, tag, p.url)
            }
            builder.addAction(
                NotificationCompat.Action.Builder(R.drawable.ic_notification, "Approve", approveIntent)
                    .setAuthenticationRequired(p.dangerous && sdkInt >= Build.VERSION_CODES.S)
                    .build(),
            )
            val deny = NotificationCompat.Action.Builder(
                R.drawable.ic_notification,
                "Deny",
                broadcast(ActionReceiver.ACTION_DENY, origin, sessionId, permId, tag, p.url),
            ).setAuthenticationRequired(false).build()
            builder.addAction(deny)
            // A watch or other bridged device fires actions without the phone's unlock: on a
            // dangerous card it gets Deny only.
            if (p.dangerous) builder.extend(NotificationCompat.WearableExtender().addAction(deny))
        }
        return builder.build()
    }

    private fun replyAction(origin: String, p: PushPayload, tag: String): NotificationCompat.Action {
        val input = RemoteInput.Builder(ActionReceiver.KEY_REPLY_TEXT).setLabel("Reply").build()
        // Mutable (the system writes the RemoteInput text into it), so it carries no extras that
        // say where the reply goes: only a nonce in the data URI, resolved by [ReplyTargets].
        val data = targets.put(ReplyTargets.Target(origin, p.sessionId!!, tag, p.url))
        val mutability = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) PendingIntent.FLAG_MUTABLE else 0
        val intent = PendingIntent.getBroadcast(
            context,
            0,
            Intent(context, ActionReceiver::class.java).setAction(ActionReceiver.ACTION_REPLY).setData(data),
            PendingIntent.FLAG_UPDATE_CURRENT or mutability,
        )
        return NotificationCompat.Action.Builder(R.drawable.ic_notification, "Reply", intent)
            .addRemoteInput(input)
            .setSemanticAction(NotificationCompat.Action.SEMANTIC_ACTION_REPLY)
            .setShowsUserInterface(false)
            .build()
    }

    /** An immutable explicit broadcast to [ActionReceiver]; the data URI keeps one PendingIntent per tag. */
    private fun broadcast(
        action: String,
        origin: String,
        sessionId: String,
        permId: String,
        tag: String,
        url: String?,
    ): PendingIntent {
        val intent = Intent(context, ActionReceiver::class.java)
            .setAction(action)
            .setData(uniqueUri(tag))
            .putExtra(ActionReceiver.EXTRA_ORIGIN, origin)
            .putExtra(ActionReceiver.EXTRA_SESSION_ID, sessionId)
            .putExtra(ActionReceiver.EXTRA_TAG, tag)
            .putExtra(ActionReceiver.EXTRA_PERM_ID, permId)
        url?.let { intent.putExtra(ActionReceiver.EXTRA_URL, it) }
        return PendingIntent.getBroadcast(
            context,
            0,
            intent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
    }

    private fun openIntent(origin: String, path: String?, tag: String): PendingIntent = openIntent(context, origin, path, tag)

    companion object {
        /**
         * Immutable: opens the app at [path] on [origin] through the non-exported notification link
         * (validated again by [WebHostActivity] before it loads). [tag] keeps one PendingIntent per notification.
         */
        fun openIntent(context: Context, origin: String, path: String?, tag: String): PendingIntent {
            val intent = WebHostActivity.notificationIntent(context, origin, path).setData(uniqueUri(tag))
            return PendingIntent.getActivity(
                context,
                0,
                intent,
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
            )
        }

        private fun uniqueUri(tag: String): Uri =
            Uri.Builder().scheme("viberpit-notification").authority("tag").appendPath(tag).build()

        /** The tag of an untagged payload (sw.js uses the same), so those replace one another. */
        const val GENERIC_TAG = "viberpit"
        private const val SUCCESS_TIMEOUT_MS = 4_000L

        fun idFor(tag: String): Int = tag.hashCode()

        private fun groupKey(sessionId: String) = "session:$sessionId"

        /**
         * Whether a payload from a server with this registration is shown: only while the
         * registration is live ([PushState.Active], or [PushState.Error] — a transient failure).
         * No record (a removed server) or [PushState.NeedsSignIn] (its device token was revoked or
         * expired) drops a late message rather than showing it.
         */
        fun renders(record: PushRecord?): Boolean =
            record?.state is PushState.Active || record?.state is PushState.Error

        /**
         * Makes the renderer the [PushMessageSink]. A payload is shown only for a server this phone
         * is registered with ([renders]); anything else is dropped. A push for the active server
         * also refreshes the home-screen widget ([widgetRefresh], [WidgetWork.onPush]); the
         * notification is rendered first and never waits on it.
         */
        fun install(
            context: Context,
            widgetRefresh: suspend (Context, String) -> Unit = WidgetWork::onPush,
        ) {
            val app = context.applicationContext
            val renderer = NotificationRenderer(app)
            PushMessageSink.current = PushMessageSink { origin, json ->
                val payload = PushPayload.parse(json) ?: return@PushMessageSink
                PushRegistrar.scope.launch {
                    if (renders(PushRecordStore.get(app).get(origin))) renderer.render(origin, payload)
                }
                // Its own coroutine: WorkManager init on a cold process must not delay the notification.
                PushRegistrar.scope.launch { widgetRefresh(app, origin) }
            }
        }
    }
}
