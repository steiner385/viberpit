package com.viberpit.android.voice

import com.viberpit.android.push.ActionOutcome
import com.viberpit.android.push.PushPayload

/** Everything the voice loop says. Pure text; the TTS wiring lives elsewhere. */
object SpokenText {
    private val LINK = Regex("\\[([^\\]]*)]\\([^)]*\\)")
    private val URL = Regex("(?:https?://|www\\.)\\S+", RegexOption.IGNORE_CASE)
    // One left-to-right pass so a backtick span's content is never rescanned: `rm -rf /tmp/*` keeps
    // its `*`. Only **x** and ~~x~~ are stripped; a single `*` pair is a glob (`*build*`), never emphasis.
    private val MARKUP = Regex(
        "(`+)([^`]*)\\1|\\*\\*(\\S(?:[^*]*?\\S)?)\\*\\*|~~(\\S(?:.*?\\S)?)~~",
    )
    private val HEADING = Regex("(?<!\\S)(?:#+|>)(?=\\s|$)")
    private val BULLET = Regex("(?m)^\\s*[-*+]\\s+")
    private val SPACES = Regex("\\s+")

    /** Markdown, backticks and URLs removed: they read badly aloud and a URL is never useful by ear. */
    private fun plain(text: String): String = text
        .replace(LINK, "$1")
        .replace(URL, " ")
        .replace(BULLET, "")
        .replace(MARKUP) { m -> m.groupValues.drop(2).firstOrNull { it.isNotEmpty() }.orEmpty() }
        .replace("`", "")
        .replace(HEADING, "")
        .replace(SPACES, " ")
        .trim()

    fun announce(item: PushPayload, locked: Boolean): String {
        val body = plain(item.body).ifEmpty { plain(item.title) }.ifEmpty { "ViberPit" }
        val suffix = when (item.kind) {
            PushPayload.PERMISSION_NEEDED ->
                if (item.dangerous && locked) "That one needs you to unlock to approve. Say deny, or skip."
                else "Approve or deny?"
            PushPayload.NEEDS_INPUT ->
                if (item.handBack) "Say reply and your answer, or skip." else "Open ViberPit to answer."
            PushPayload.DECISION_NEEDED -> "Open ViberPit to decide."
            else -> return body
        }
        return if (body.last() in ".!?") "$body $suffix" else "$body. $suffix"
    }

    fun readBack(text: String): String = "Sending: $text. Say send or cancel."

    fun outcome(outcome: ActionOutcome): String = outcome.copy

    const val cleared = "That one was answered."
    const val skipped = "Skipped. It's still in the app."

    fun started(needsYou: Int): String = when (needsYou) {
        0 -> "Voice is on. I'll tell you when something needs you."
        1 -> "Voice is on. 1 session is waiting for you in the app."
        else -> "Voice is on. $needsYou sessions are waiting for you in the app."
    }

    /** After a reconnect: sessions that started waiting while the watch was down (their cards were missed). */
    fun moreWaiting(count: Int): String =
        if (count == 1) "1 more session is waiting for you in the app."
        else "$count more sessions are waiting for you in the app."
}
