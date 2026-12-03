package com.viberpit.android.voice

/**
 * What the user said to the voice loop. Deliberately a closed, exact-match grammar: anything
 * hedged, negated, questioned or merely assenting parses as [Unknown], and the loop asks again.
 */
sealed interface VoiceCommand {
    object Approve : VoiceCommand
    object Deny : VoiceCommand
    object Skip : VoiceCommand
    object Repeat : VoiceCommand
    object Send : VoiceCommand
    object Cancel : VoiceCommand
    object Stop : VoiceCommand
    object Unknown : VoiceCommand

    /** The user's own words, kept in their original casing. [toString] leaves the text out. */
    data class Reply(val text: String) : VoiceCommand {
        override fun toString(): String = "Reply"
    }

    companion object {
        private val PHRASES: Map<String, VoiceCommand> = mapOf(
            "approve" to Approve, "allow" to Approve, "approve it" to Approve, "allow it" to Approve,
            "deny" to Deny, "reject" to Deny, "block" to Deny, "deny it" to Deny,
            "skip" to Skip, "later" to Skip, "next" to Skip,
            "repeat" to Repeat, "say again" to Repeat, "again" to Repeat,
            "send" to Send, "send it" to Send,
            "cancel" to Cancel,
            "stop listening" to Stop, "voice off" to Stop,
        )
        private val REPLY = Regex("^(?:reply|answer|tell\\s+it)\\b[\\s,:.\\-]*(.*)$", setOf(RegexOption.IGNORE_CASE, RegexOption.DOT_MATCHES_ALL))
        private const val QUESTION_MARKS = "?？¿‽⁇⸮❓❔﹖\u061F\u037E"
        private val NON_WORD = Regex("[^\\p{L}\\p{N}']+")
        private val NEGATIONS = setOf("no", "not", "never", "nope", "dont", "cant", "wont", "cannot")

        /** [utterance] is a recognizer transcript; nothing here logs it. */
        fun parse(utterance: String): VoiceCommand {
            val raw = utterance.trim()
            REPLY.matchEntire(raw)?.groupValues?.get(1)?.trim()
                ?.takeIf { text -> text.any { it.isLetterOrDigit() } }
                ?.let { return Reply(it) }
            // A question is not an instruction ("approve?").
            if (raw.any { it in QUESTION_MARKS }) return Unknown
            val words = raw.lowercase().replace('’', '\'').split(NON_WORD).filter { it.isNotEmpty() }
            if (words.any { it in NEGATIONS || it.endsWith("n't") }) return Unknown
            return PHRASES[words.joinToString(" ")] ?: Unknown
        }
    }
}
