package com.viberpit.android.push

import org.json.JSONException
import org.json.JSONObject

/**
 * One decrypted Web Push payload, as `server/sessions/push.py` builds it: `title`, `body`
 * (≤140), `url`, `tag`, `kind`, `sessionId`, and per kind `permId`/`tool`/`dangerous`,
 * `proposalId`/`product`, `handBack`. A clear is `{"kind":"clear","tag"}` only.
 *
 * [toString] carries only [kind] and [tag]: the title and body can hold session text.
 */
class PushPayload(
    /** The event class; `""` for a legacy payload without one (rendered generic). */
    val kind: String,
    val title: String,
    val body: String,
    val url: String?,
    val tag: String?,
    val sessionId: String?,
    val permId: String?,
    val tool: String?,
    val dangerous: Boolean,
    val proposalId: String?,
    val product: String?,
    val handBack: Boolean,
) {
    val isClear: Boolean get() = kind == CLEAR

    /** Approve/Deny can be answered only with both ids. */
    val canAnswerPermission: Boolean get() = kind == PERMISSION_NEEDED && sessionId != null && permId != null

    /** A hand-back asks the user something: Reply posts the answer as the next prompt. */
    val canReply: Boolean get() = kind == NEEDS_INPUT && handBack && sessionId != null

    override fun toString(): String = "PushPayload(kind=$kind, tag=$tag)"

    companion object {
        const val CLEAR = "clear"
        const val PERMISSION_NEEDED = "permission_needed"
        const val NEEDS_INPUT = "needs_input"
        const val DECISION_NEEDED = "decision_needed"
        const val SESSION_ENDED = "session_ended"
        private const val DEFAULT_TITLE = "ViberPit"

        /**
         * Tolerant: unknown kinds and missing fields still render (generic); a field of the wrong
         * type reads as absent. Null only when there is nothing to act on: not a JSON object, or a
         * clear without a tag (a tagless clear would mean "clear everything" — never, as in sw.js).
         */
        fun parse(json: String): PushPayload? {
            val o = try {
                JSONObject(json)
            } catch (_: JSONException) {
                return null
            }
            val kind = o.text("kind").orEmpty()
            val tag = o.text("tag")
            if (kind == CLEAR && tag == null) return null
            return PushPayload(
                kind = kind,
                title = o.text("title") ?: DEFAULT_TITLE,
                body = o.text("body").orEmpty(),
                url = o.text("url"),
                tag = tag,
                sessionId = o.id("sessionId"),
                permId = o.id("permId"),
                tool = o.text("tool"),
                // Fail closed: a permission that does not say it is safe is treated as dangerous.
                dangerous = (o.opt("dangerous") as? Boolean) ?: (kind == PERMISSION_NEEDED),
                proposalId = o.text("proposalId"),
                product = o.text("product"),
                handBack = o.opt("handBack") == true,
            )
        }

        /**
         * An id used as a URL path segment: non-empty and not `.` / `..`, which OkHttp's
         * `addPathSegment` would treat as path navigation (`/permissions/..` → another endpoint).
         */
        fun isSafeId(id: String?): Boolean = !id.isNullOrEmpty() && id != "." && id != ".."

        private fun JSONObject.id(key: String): String? = text(key)?.takeIf { isSafeId(it) }

        /** A non-blank string field, else null (absent, JSON null, or another type). */
        private fun JSONObject.text(key: String): String? = (opt(key) as? String)?.takeIf { it.isNotBlank() }
    }
}
