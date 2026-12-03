package com.viberpit.android.server

import java.net.URI

/**
 * Server-URL rules. This is the single enforcement point for cleartext: the platform
 * network security config permits it (XML cannot express a CIDR), so anything that
 * loads an origin must have it blessed by [normalize] first.
 */
object ServerUrl {
    private const val DEBUG_ONLY_HOST_EMULATOR = "10.0.2.2"
    private const val DEBUG_ONLY_HOST_LOCAL = "localhost"

    /** The DNS limit for a full name. */
    private const val MAX_HOST_LENGTH = 253

    /** Returns an origin (`scheme://host[:port]`, no path or trailing slash). */
    fun normalize(input: String, debug: Boolean): Result<String> {
        val trimmed = input.trim()
        if (trimmed.isEmpty()) return fail("Enter your server address.")

        val withScheme = if ("://" in trimmed) trimmed else "https://$trimmed"
        val uri = try {
            URI(withScheme)
        } catch (_: Exception) {
            return fail("That does not look like a valid address.")
        }

        val scheme = uri.scheme?.lowercase()
        if (scheme != "http" && scheme != "https") {
            return fail("Only https:// addresses are supported.")
        }
        if (uri.userInfo != null) return fail("Remove the username and password from the address.")
        val host = uri.host?.lowercase()
        if (host.isNullOrEmpty()) return fail("That does not look like a valid address.")
        if (host.length > MAX_HOST_LENGTH) return fail("That server address is too long.")

        if (scheme == "http" && !cleartextAllowed(host, debug)) {
            return fail(
                "http:// is only allowed for Tailscale addresses (100.64.0.0/10). " +
                    "Use https:// for this server.",
            )
        }

        val port = if (uri.port == -1) "" else ":${uri.port}"
        return Result.success("$scheme://$host$port")
    }

    private fun cleartextAllowed(host: String, debug: Boolean): Boolean {
        if (isTailscaleIpv4(host)) return true
        return debug && (host == DEBUG_ONLY_HOST_EMULATOR || host == DEBUG_ONLY_HOST_LOCAL)
    }

    /** True for a dotted-quad inside 100.64.0.0/10 (Tailscale CGNAT range). */
    private fun isTailscaleIpv4(host: String): Boolean {
        val parts = host.split('.')
        if (parts.size != 4) return false
        val octets = parts.map { p ->
            // Leading zeros are rejected: inet_aton-style parsers read 064 as octal.
            if (p.isEmpty() || p.length > 3 || !p.all { it in '0'..'9' }) return false
            if (p.length > 1 && p[0] == '0') return false
            p.toInt().also { if (it > 255) return false }
        }
        return octets[0] == 100 && octets[1] in 64..127
    }

    private fun fail(message: String): Result<String> = Result.failure(IllegalArgumentException(message))
}
