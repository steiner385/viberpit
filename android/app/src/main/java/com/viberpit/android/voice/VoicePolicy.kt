package com.viberpit.android.voice

import com.viberpit.android.push.ActionRequest
import com.viberpit.android.push.PushPayload

sealed interface VoiceDecision {
    /** Perform this request (through the same ActionPerformer as a notification tap). */
    data class Act(val request: ActionRequest) : VoiceDecision

    /** Say [copy] and do nothing; the item stays pending. */
    data class Refuse(val copy: String) : VoiceDecision

    /** Read [text] back and wait for send or cancel. [toString] leaves the text out. */
    data class ConfirmReply(val text: String) : VoiceDecision {
        override fun toString(): String = "ConfirmReply"
    }

    object Next : VoiceDecision
    object AskAgain : VoiceDecision
    object StopLoop : VoiceDecision
}

/**
 * The only place voice safety lives: what a spoken command may do to an item.
 * - A dangerous permission is never approved by voice while the device is locked; deny always works.
 * - A reply is dictated, read back, and sent only by a following Send for that same item; any
 *   other command (including Cancel) drops it.
 * One instance per voice loop; [origin] is the server the items came from.
 */
class VoicePolicy(private val origin: String) {
    /** Bound to the exact [item] instance: a refreshed same-tag item is a different question. */
    private class PendingReply(val item: PushPayload, val text: String)

    private var pending: PendingReply? = null

    /** Forgets any dictated reply: the loop calls this whenever it starts (or restarts) an item. */
    @Synchronized
    fun drop() {
        pending = null
    }

    @Synchronized
    fun decide(item: PushPayload, command: VoiceCommand, locked: Boolean): VoiceDecision {
        val waiting = pending
        pending = null
        val tag = item.tag
        return when (command) {
            VoiceCommand.Approve -> when {
                !item.canAnswerPermission || tag == null -> VoiceDecision.AskAgain
                item.dangerous && locked -> VoiceDecision.Refuse(NEEDS_UNLOCK)
                else -> VoiceDecision.Act(ActionRequest.approve(origin, item.sessionId.orEmpty(), item.permId.orEmpty(), tag, item.url))
            }
            VoiceCommand.Deny ->
                if (!item.canAnswerPermission || tag == null) VoiceDecision.AskAgain
                else VoiceDecision.Act(ActionRequest.deny(origin, item.sessionId.orEmpty(), item.permId.orEmpty(), tag, item.url))
            is VoiceCommand.Reply -> {
                val text = command.text.trim()
                if (!item.canReply || tag == null || text.isEmpty()) {
                    VoiceDecision.AskAgain
                } else {
                    pending = PendingReply(item, text)
                    VoiceDecision.ConfirmReply(text)
                }
            }
            VoiceCommand.Send ->
                if (waiting != null && waiting.item === item && item.canReply) {
                    VoiceDecision.Act(ActionRequest.reply(origin, item.sessionId.orEmpty(), waiting.text, waiting.item.tag.orEmpty(), item.url))
                } else {
                    VoiceDecision.AskAgain
                }
            VoiceCommand.Skip -> VoiceDecision.Next
            VoiceCommand.Stop -> VoiceDecision.StopLoop
            VoiceCommand.Repeat, VoiceCommand.Cancel, VoiceCommand.Unknown -> VoiceDecision.AskAgain
        }
    }

    private companion object {
        const val NEEDS_UNLOCK = "That one needs you to unlock."
    }
}
