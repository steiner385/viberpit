package com.viberpit.android.server

import android.net.Uri

/**
 * The add-server link web Settings shows as a QR code: `viberpit://connect?server=<origin>`.
 *
 * It reaches the exported picker from any app (the camera, a browser, a message), so every
 * part of it is untrusted: the link must be exactly that shape (one `server` parameter, nothing
 * else), and the value goes through [ServerUrl.normalize] like a typed address. Parsing never
 * saves anything; the picker asks first and probes on "Add".
 */
object ConnectLink {
    const val SCHEME = "viberpit"
    const val HOST = "connect"
    private const val PARAM = "server"
    const val MAX_SERVER_LENGTH = 2048

    private const val NOT_A_LINK = "That is not a ViberPit add-server link."

    /** The normalized origin, or a failure whose message is the copy to show. */
    fun parse(uri: Uri?, debug: Boolean): Result<String> {
        if (uri == null || !uri.isHierarchical) return fail(NOT_A_LINK)
        // Case-sensitive on purpose: the intent filter matches exactly these.
        if (uri.scheme != SCHEME || uri.host != HOST) return fail(NOT_A_LINK)
        if (uri.encodedUserInfo != null || uri.port != -1 || uri.fragment != null) return fail(NOT_A_LINK)
        if (!uri.encodedPath.isNullOrEmpty()) return fail(NOT_A_LINK)
        // Parsed by hand: Uri decodes parameter names but matches values on the raw name, so
        // `server=a&serv%65r=b` would read as one `server`. Exactly one pair, whose decoded name is `server`.
        val pair = uri.encodedQuery?.split('&')?.singleOrNull() ?: return fail(NOT_A_LINK)
        val eq = pair.indexOf('=')
        if (eq < 0 || Uri.decode(pair.substring(0, eq)) != PARAM) return fail(NOT_A_LINK)
        val server = Uri.decode(pair.substring(eq + 1))
        if (server.length > MAX_SERVER_LENGTH) return fail("That server address is too long.")
        return ServerUrl.normalize(server, debug)
    }

    private fun fail(message: String): Result<String> = Result.failure(IllegalArgumentException(message))
}
