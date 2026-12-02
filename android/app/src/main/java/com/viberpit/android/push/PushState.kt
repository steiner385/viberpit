package com.viberpit.android.push

/** Where this phone's push registration for one server stands. Persisted by [PushRecordStore]. */
sealed interface PushState {
    /** The server holds this phone's UnifiedPush endpoint and keys. */
    data object Active : PushState

    /** No UnifiedPush distributor is installed (or the user picked none). */
    data object NoDistributor : PushState

    /** The server has no VAPID key, so it sends no Web Push at all. */
    data object ServerHasNoPush : PushState

    /** No device token, or the server answered 401: the next page load re-mints one. */
    data object NeedsSignIn : PushState

    data class Error(val message: String) : PushState

    companion object {
        private const val ERROR_PREFIX = "error:"

        fun encode(state: PushState): String = when (state) {
            Active -> "active"
            NoDistributor -> "no_distributor"
            ServerHasNoPush -> "server_has_no_push"
            NeedsSignIn -> "needs_sign_in"
            is Error -> ERROR_PREFIX + state.message
        }

        fun decode(raw: String?): PushState? = when {
            raw == null -> null
            raw == "active" -> Active
            raw == "no_distributor" -> NoDistributor
            raw == "server_has_no_push" -> ServerHasNoPush
            raw == "needs_sign_in" -> NeedsSignIn
            raw.startsWith(ERROR_PREFIX) -> Error(raw.removePrefix(ERROR_PREFIX))
            else -> null
        }
    }
}

/** The in-app banner's copy: every state but [PushState.Active] says why there are no notifications. */
object PushBanner {
    const val GET_NTFY = "Get ntfy"
    const val TRY_AGAIN = "Try again"

    /** ntfy's Play Store id (verified against its Play listing). */
    const val NTFY_PACKAGE = "io.heckel.ntfy"

    fun text(state: PushState?): String? = when (state) {
        null, PushState.Active -> null
        PushState.NoDistributor -> "To get notifications, install a UnifiedPush app such as ntfy, then come back."
        PushState.ServerHasNoPush -> "This server hasn't enabled push notifications (VAPID key not set)."
        PushState.NeedsSignIn -> "Sign in to turn on notifications."
        is PushState.Error -> "Notifications aren't working: ${state.message}"
    }

    fun offersNtfy(state: PushState?): Boolean = state == PushState.NoDistributor

    /** Errors (a cancelled distributor picker among them) can be retried without restarting the app. */
    fun offersRetry(state: PushState?): Boolean = state is PushState.Error
}
