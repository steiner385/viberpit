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

    /** Where to return after a main-frame load escaped the origin: the last good page, else the root. */
    fun recoveryUrl(serverOrigin: String, lastGood: String?): String =
        if (lastGood != null && isSameOrigin(serverOrigin, lastGood)) lastGood else serverOrigin

    /** What the onPageStarted backstop does with a main-frame load. */
    enum class PageStart {
        /** Let it load. */
        Accept,

        /** Stop it; the governor decides where to go next. */
        Bounce,

        /** Stop it and do nothing else (halted, or no blessed origin yet). */
        Stop,
    }

    /** The only page a halted host loads: it replaces whatever was showing. */
    const val HALTED_URL = "about:blank"

    /**
     * Backstop decision for a main-frame start. Fails closed: without an origin nothing loads,
     * and a halted host stops every start (same-origin too) except its own [HALTED_URL].
     */
    fun onMainFrameStart(serverOrigin: String?, url: String, halted: Boolean): PageStart = when {
        serverOrigin == null -> PageStart.Stop
        halted -> if (url == HALTED_URL) PageStart.Accept else PageStart.Stop
        isSameOrigin(serverOrigin, url) -> PageStart.Accept
        else -> PageStart.Bounce
    }

    /**
     * shouldInterceptRequest: answer a main-frame request off the server origin with an empty
     * page. onPageStarted fires too late to stop a foreign document's first script (which would
     * already see `window.ViberPitAndroid`), so foreign main-frame content never reaches the WebView.
     */
    fun blanksRequest(serverOrigin: String?, url: String, mainFrame: Boolean): Boolean =
        mainFrame && (serverOrigin == null || !isSameOrigin(serverOrigin, url))

    /** True when every restored history entry is on the server origin. */
    fun historyStaysOnOrigin(serverOrigin: String, urls: List<String>): Boolean =
        urls.all { isSameOrigin(serverOrigin, it) }

    /**
     * The page a notification tap opens: [path] (the payload's `url`, a path or an absolute URL)
     * resolved against [serverOrigin]. Null — load the root instead — when the notification came
     * from another server ([linkOrigin]), or the result leaves the server's origin (`//evil.com`,
     * `https://…@evil.com`, `javascript:`, a different port or scheme) or does not parse.
     */
    fun deepLink(serverOrigin: String, linkOrigin: String?, path: String?): String? {
        if (path.isNullOrBlank()) return null
        if (linkOrigin != null && !isSameOrigin(serverOrigin, linkOrigin)) return null
        val resolved = try {
            URI("$serverOrigin/").resolve(path.trim()).toString()
        } catch (_: Exception) {
            return null
        }
        return resolved.takeIf { isSameOrigin(serverOrigin, it) }
    }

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
