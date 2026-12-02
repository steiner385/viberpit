package com.viberpit.android.web

import java.net.URI

/**
 * Origin lock for the WebView host: only the chosen server's origin loads inside the app;
 * every other web link leaves for a Custom Tab, and non-web schemes are dropped.
 */
object NavigationPolicy {
    enum class Decision { InWebView, CustomTab, Deny }

    fun decide(serverOrigin: String, url: String): Decision {
        val target = parse(url) ?: return Decision.Deny
        if (target.scheme != "http" && target.scheme != "https") return Decision.Deny
        if (target.host.isEmpty()) return Decision.Deny
        val server = parse(serverOrigin) ?: return Decision.CustomTab
        return if (target == server) Decision.InWebView else Decision.CustomTab
    }

    /** True when [url] is on [serverOrigin] (scheme + host + port). */
    fun isSameOrigin(serverOrigin: String, url: String): Boolean =
        decide(serverOrigin, url) == Decision.InWebView

    private data class Origin(val scheme: String, val host: String, val port: Int)

    private fun parse(raw: String): Origin? {
        val uri = try {
            URI(raw.trim())
        } catch (_: Exception) {
            return null
        }
        val scheme = uri.scheme?.lowercase() ?: return null
        val host = uri.host?.lowercase()
        if (host.isNullOrEmpty()) {
            // Host-less schemes (javascript:, intent://…, file:///) still parse; they are not web origins.
            return Origin(scheme, "", -1)
        }
        val port = if (uri.port != -1) uri.port else when (scheme) {
            "http" -> 80
            "https" -> 443
            else -> -1
        }
        return Origin(scheme, host, port)
    }
}
