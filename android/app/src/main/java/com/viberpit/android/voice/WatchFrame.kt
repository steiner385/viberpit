package com.viberpit.android.voice

import com.viberpit.android.push.PushPayload
import org.json.JSONException
import org.json.JSONObject

/** The server's coarse view of a session, as `server/bridge/device_watch.py` sends it. */
enum class Phase {
    Working,
    NeedsYou,
    Finished,
    Other,
    ;

    companion object {
        /** Anything the server may add later reads as [Other]. */
        fun parse(wire: String?): Phase = when (wire) {
            "working" -> Working
            "needs_you" -> NeedsYou
            "finished" -> Finished
            else -> Other
        }
    }
}

data class SessionPhase(val sessionId: String, val status: String, val phase: Phase)

/** What [WatchSocket.frames] emits. None of these is ever logged. */
sealed interface WatchFrame {
    data class Snapshot(val sessions: List<SessionPhase>) : WatchFrame

    data class Status(val session: SessionPhase) : WatchFrame

    data class Attention(val payload: PushPayload) : WatchFrame

    /** The socket is open (the snapshot follows). */
    data object Connected : WatchFrame

    /** Connection lost; attempt [attempt] (1-based) is about to be made after a backoff. */
    data class Reconnecting(val attempt: Int) : WatchFrame

    /** The device token is gone or revoked; the flow ends after this. */
    data object SignedOut : WatchFrame

    companion object {
        /**
         * One server text frame. Null for anything unusable: not JSON, an unknown `type`, or a
         * bad session id (a snapshot drops just its bad entries).
         */
        fun parse(text: String): WatchFrame? {
            val o = try {
                JSONObject(text)
            } catch (_: JSONException) {
                return null
            }
            return when (o.opt("type")) {
                "statusSnapshot" -> {
                    val arr = o.optJSONArray("sessions") ?: return null
                    Snapshot((0 until arr.length()).mapNotNull { sessionPhase(arr.optJSONObject(it)) })
                }
                "status" -> sessionPhase(o)?.let(::Status)
                // PushPayload nulls an unsafe id and keeps the rest; here a present unsafe id drops the frame.
                "attention" -> if (ID_KEYS.any { o.has(it) && !isSafe(o.opt(it)) }) null else PushPayload.parse(text)?.let(::Attention)
                else -> null
            }
        }

        private val ID_KEYS = listOf("sessionId", "permId")

        /** A non-string id reads as absent in PushPayload; a string must pass [PushPayload.isSafeId]. */
        private fun isSafe(v: Any?): Boolean = v !is String || PushPayload.isSafeId(v)

        private fun sessionPhase(o: JSONObject?): SessionPhase? {
            if (o == null) return null
            val id = o.opt("sessionId") as? String
            if (!PushPayload.isSafeId(id)) return null
            val status = o.opt("status") as? String ?: return null
            return SessionPhase(id!!, status, Phase.parse(o.opt("phase") as? String))
        }
    }
}
