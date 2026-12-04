package com.viberpit.android.web

import android.Manifest
import android.annotation.SuppressLint
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Message
import android.os.SystemClock
import android.view.View
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.TextView
import java.io.ByteArrayInputStream
import android.view.Menu
import android.view.MenuItem
import android.webkit.PermissionRequest
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import androidx.activity.ComponentActivity
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.browser.customtabs.CustomTabsIntent
import androidx.compose.material3.MaterialTheme
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.platform.ComposeView
import androidx.lifecycle.lifecycleScope
import androidx.webkit.JavaScriptReplyProxy
import androidx.webkit.WebSettingsCompat
import androidx.webkit.WebViewCompat
import androidx.webkit.WebViewFeature
import com.viberpit.android.BuildConfig
import com.viberpit.android.MainActivity
import com.viberpit.android.auth.DeviceAuth
import com.viberpit.android.auth.DeviceTokenStore
import com.viberpit.android.auth.TokenLookup
import com.viberpit.android.bridge.BridgeContract
import com.viberpit.android.bridge.ActivityVoiceBridge
import com.viberpit.android.bridge.NativeBridge
import com.viberpit.android.push.PushRecordStore
import com.viberpit.android.push.PushRegistrar
import com.viberpit.android.push.PushState
import com.viberpit.android.push.UnifiedPushConnector
import com.viberpit.android.server.ServerStore
import com.viberpit.android.share.FileShareInbox
import com.viberpit.android.ui.PushStatusBanner
import com.viberpit.android.ui.openNtfyListing
import com.viberpit.android.widget.WidgetWork
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Job
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch

/** Hosts the chosen server's own SPA, locked to that origin (see [NavigationPolicy]). */
class WebHostActivity : ComponentActivity() {
    private lateinit var webView: WebView
    @Volatile private var origin: String? = null // also read by shouldInterceptRequest's thread
    private var pendingMic: PermissionRequest? = null

    /**
     * The reply channel of the current page: taken from the most recent accepted (server-origin,
     * main-frame) bridge message and dropped in onPageStarted, so a web-method push never reaches a
     * document that has not yet spoken to the bridge. Main thread only.
     */
    private var pageProxy: JavaScriptReplyProxy? = null
    private var lastGoodUrl: String? = null
    private val governor = RedirectGovernor()
    private var halted = false
    private lateinit var errorView: TextView
    private val fileChooser = FileChooser(this)
    private val revalidation = RevalidationThrottle()
    private val remint = RevalidationThrottle() // at most one deviceTokenNeeded nudge per interval
    private val shareInbox by lazy { FileShareInbox.get(applicationContext) }

    /** The share the current page was last told about: onNewIntent and the onResume after it nudge once. */
    private var nudgedShareId: String? = null
    private val pushRecords by lazy { PushRecordStore.get(applicationContext) }
    private val pushRegistrar by lazy {
        // This activity as the connector's context: the distributor choice may show the OS picker.
        PushRegistrar(DeviceTokenStore.get(applicationContext), pushRecords, UnifiedPushConnector(this))
    }
    private var pushState by mutableStateOf<PushState?>(null)
    private var dismissedPushState by mutableStateOf<PushState?>(null)
    private var pushJob: Job? = null // one registration at a time: the distributor picker must not stack
    private var pushReloaded = false // a push 401 reloads the page at most once per window

    // Android 13+: asked once per install, the first time a registration goes Active.
    private val notificationPermission = registerForActivityResult(ActivityResultContracts.RequestPermission()) {}

    private val micPermission = registerForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
        val request = pendingMic ?: return@registerForActivityResult
        pendingMic = null
        if (granted) grantMic(request) else request.deny()
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        webView = WebView(this)
        errorView = TextView(this).apply {
            text = "This server keeps redirecting away.\nUse the menu to switch server."
            textSize = 18f
            setPadding(48, 48, 48, 48)
            visibility = View.GONE
        }
        val banner = ComposeView(this).apply {
            setContent {
                MaterialTheme {
                    val state = pushState
                    if (state != dismissedPushState) {
                        PushStatusBanner(
                            state = state,
                            onGetNtfy = { openNtfyListing(this@WebHostActivity) },
                            onTryAgain = {
                                dismissedPushState = null
                                origin?.let { registerPush(it) }
                            },
                            onDismiss = { dismissedPushState = state },
                        )
                    }
                }
            }
        }
        setContentView(LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            addView(banner, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT))
            addView(
                FrameLayout(this@WebHostActivity).apply {
                    addView(webView)
                    addView(errorView)
                },
                LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f),
            )
        })
        configure(webView)
        onBackPressedDispatcher.addCallback(
            this,
            object : OnBackPressedCallback(true) {
                override fun handleOnBackPressed() {
                    // A halted host never walks back into the history that bounced it.
                    if (!halted && webView.canGoBack()) webView.goBack() else finish()
                }
            },
        )
        lifecycleScope.launch {
            val store = ServerStore.get(applicationContext)
            // A notification from another saved server opens that server (setActive ignores unknown origins).
            val link = notificationLink(intent)
            link?.let { store.setActive(it.first) }
            val active = store.active.first()
            // Re-validate: a stored http origin must still pass the cleartext rules.
            val startup = HostStartup.decide(active?.origin, BuildConfig.DEBUG)
            if (startup !is HostStartup.Open || active == null) {
                // Clear a rejected origin first, or the picker relaunches this activity forever.
                if (startup is HostStartup.Pick && startup.clearActive) store.clearActive()
                openPicker()
                return@launch
            }
            val blessed = startup.origin
            // Counts as this window's revalidation, before `origin` is set, so the onResume that
            // follows onCreate does not send a second /api/auth/me.
            revalidation.shouldRun(SystemClock.elapsedRealtime())
            origin = blessed
            title = active.label
            val tokens = DeviceTokenStore.get(applicationContext)
            // Before the first load: a token revoked server-side is dropped here, so this load's
            // web handshake sees hasDeviceToken() == "false" and mints a fresh one.
            DeviceAuth(tokens).revalidate(blessed)
            observePush(blessed)
            val voice = ActivityVoiceBridge(this@WebHostActivity, blessed, lifecycleScope).also { it.warm() }
            attachBridge(
                NativeBridge(
                    blessed,
                    tokens,
                    pushRecords,
                    onTokenStored = {
                        registerPush(blessed)
                        // A widget showing "Sign in" asks again now, not at the next push or period.
                        lifecycleScope.launch { WidgetWork.refreshSoon(applicationContext) }
                    },
                    voice = voice,
                    share = shareInbox,
                ),
                blessed,
            )
            registerPush(blessed)
            if (savedInstanceState == null) {
                webView.loadUrl(link?.let { NavigationPolicy.deepLink(blessed, it.first, it.second) } ?: blessed)
            } else {
                val history = webView.restoreState(savedInstanceState)
                val urls = history?.let { h -> (0 until h.size).mapNotNull { h.getItemAtIndex(it).url } }
                if (urls == null || !NavigationPolicy.historyStaysOnOrigin(blessed, urls)) webView.loadUrl(blessed)
            }
        }
    }

    /**
     * A token revoked in Settings › Devices while the app sat in the background is noticed on
     * return (throttled by [revalidation]); only when it was cleared does the page reload, so that
     * load's handshake mints a fresh one.
     */
    override fun onResume() {
        super.onResume()
        val server = origin ?: return // onCreate has not opened a server yet; it revalidates itself
        nudgeIfShareWaiting()
        nudgeIfTokenNeeded()
        // "Install ntfy, then come back": only that state retries on resume. A declined picker
        // (an Error) waits for the next launch, so cancelling it never re-opens it on every resume.
        if (!halted && pushState == PushState.NoDistributor) registerPush(server)
        if (halted || !revalidation.shouldRun(SystemClock.elapsedRealtime())) return
        lifecycleScope.launch {
            val cleared = DeviceAuth(DeviceTokenStore.get(applicationContext)).revalidate(server)
            if (!cleared) return@launch
            // The token is gone: reset this server's push record, or capabilities() keeps claiming
            // "notifications" and the web hides its own toggle. No picker, no server call.
            pushRegistrar.register(server)
            if (!halted && origin == server) webView.reload()
        }
    }

    /** A notification tap while this host is on top: open its page, or restart on its server. */
    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        nudgeIfShareWaiting() // the share target reopens this host on top (CLEAR_TOP, no extras)
        val (linkOrigin, path) = notificationLink(intent) ?: return
        val server = origin ?: return // onCreate is still opening a server; it read the link itself
        if (NavigationPolicy.isSameOrigin(server, linkOrigin)) {
            if (!halted) NavigationPolicy.deepLink(server, linkOrigin, path)?.let { webView.loadUrl(it) }
            return
        }
        lifecycleScope.launch {
            ServerStore.get(applicationContext).setActive(linkOrigin)
            val fresh = Intent(intent).setFlags(0)
            finish()
            startActivity(fresh)
        }
    }

    override fun onSaveInstanceState(outState: Bundle) {
        super.onSaveInstanceState(outState)
        webView.saveState(outState)
    }

    override fun onDestroy() {
        webView.destroy()
        super.onDestroy()
    }

    override fun onCreateOptionsMenu(menu: Menu): Boolean {
        menu.add(Menu.NONE, MENU_SWITCH, Menu.NONE, "Switch server")
        return true
    }

    override fun onOptionsItemSelected(item: MenuItem): Boolean {
        if (item.itemId != MENU_SWITCH) return super.onOptionsItemSelected(item)
        lifecycleScope.launch {
            ServerStore.get(applicationContext).clearActive()
            openPicker()
        }
        return true
    }

    private fun openPicker() {
        startActivity(Intent(this, MainActivity::class.java))
        finish()
    }

    @SuppressLint("SetJavaScriptEnabled")
    private fun configure(view: WebView) {
        WebView.setWebContentsDebuggingEnabled(BuildConfig.DEBUG)
        view.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            allowFileAccess = false
            allowContentAccess = false
            mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
            setSupportMultipleWindows(true)
            javaScriptCanOpenWindowsAutomatically = true
        }
        android.webkit.CookieManager.getInstance().setAcceptThirdPartyCookies(view, false)
        if (WebViewFeature.isFeatureSupported(WebViewFeature.WEB_AUTHENTICATION)) {
            WebSettingsCompat.setWebAuthenticationSupport(
                view.settings,
                WebSettingsCompat.WEB_AUTHENTICATION_SUPPORT_FOR_APP,
            )
        }
        view.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(v: WebView, request: WebResourceRequest): Boolean =
                !route(request.url.toString(), request.isForMainFrame)

            // Background thread. Off-origin main frames get an empty body: a foreign document never
            // runs script in the host, so the onPageStarted bounce below starts from nothing.
            override fun shouldInterceptRequest(v: WebView, request: WebResourceRequest): WebResourceResponse? =
                if (NavigationPolicy.blanksRequest(origin, request.url.toString(), request.isForMainFrame)) {
                    WebResourceResponse("text/plain", "utf-8", 403, "Forbidden", emptyMap(), ByteArrayInputStream(ByteArray(0)))
                } else {
                    null
                }

            // Backstop: shouldOverrideUrlLoading is skipped for POST redirects, loadUrl and restoreState.
            override fun onPageStarted(v: WebView, url: String, favicon: android.graphics.Bitmap?) {
                pendingMic?.deny() // a mic prompt belongs to the page that asked
                pendingMic = null
                pageProxy = null // so does the reply channel
                nudgedShareId = null
                when (NavigationPolicy.onMainFrameStart(origin, url, halted)) {
                    NavigationPolicy.PageStart.Accept -> {
                        if (!halted) lastGoodUrl = url
                        return
                    }
                    NavigationPolicy.PageStart.Stop -> {
                        v.stopLoading()
                        return
                    }
                    NavigationPolicy.PageStart.Bounce -> v.stopLoading()
                }
                val server = origin ?: return
                val step = governor.onBounce(SystemClock.elapsedRealtime())
                if (step.openTab) route(url, true)
                when (step.action) {
                    RedirectGovernor.Action.RecoverLastGood ->
                        v.loadUrl(NavigationPolicy.recoveryUrl(server, lastGoodUrl))
                    RedirectGovernor.Action.Root -> {
                        lastGoodUrl = null
                        v.loadUrl(server)
                    }
                    RedirectGovernor.Action.Halt -> halt(v)
                }
            }
        }
        view.webChromeClient = object : WebChromeClient() {
            override fun onCreateWindow(v: WebView, isDialog: Boolean, isUserGesture: Boolean, resultMsg: Message): Boolean {
                if (!isUserGesture) return false // no script-initiated popups
                // target=_blank / window.open: the URL arrives only on a throwaway WebView, which
                // never loads anything itself; its first navigation is routed, then it is torn down.
                val probe = WebView(v.context)
                var handled = false
                fun finish(url: String) {
                    if (handled) return
                    handled = true
                    if (route(url, true)) v.loadUrl(url)
                    probe.post { probe.destroy() }
                }
                probe.webViewClient = object : WebViewClient() {
                    override fun shouldOverrideUrlLoading(p: WebView, request: WebResourceRequest): Boolean {
                        finish(request.url.toString())
                        return true
                    }

                    override fun onPageStarted(p: WebView, url: String, favicon: android.graphics.Bitmap?) {
                        p.stopLoading()
                        finish(url)
                    }

                    override fun shouldInterceptRequest(p: WebView, request: WebResourceRequest): WebResourceResponse =
                        WebResourceResponse("text/plain", "utf-8", ByteArrayInputStream(ByteArray(0)))
                }
                (resultMsg.obj as WebView.WebViewTransport).webView = probe
                resultMsg.sendToTarget()
                return true
            }

            override fun onPermissionRequestCanceled(request: PermissionRequest) {
                if (pendingMic == request) pendingMic = null
            }

            override fun onShowFileChooser(
                v: WebView,
                callback: ValueCallback<Array<Uri>>,
                params: FileChooserParams,
            ): Boolean = fileChooser.show(callback, params)

            override fun onPermissionRequest(request: PermissionRequest) {
                val server = origin
                val audioOnly = request.resources.contentEquals(arrayOf(PermissionRequest.RESOURCE_AUDIO_CAPTURE))
                if (server == null || !audioOnly || !NavigationPolicy.isSameOrigin(server, request.origin.toString())) {
                    request.deny()
                    return
                }
                if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED) {
                    grantMic(request)
                } else {
                    pendingMic?.deny()
                    pendingMic = request
                    micPermission.launch(Manifest.permission.RECORD_AUDIO)
                }
            }
        }
    }

    /** Terminal: blank the WebView and drop its history; only the menu or back leaves this state. */
    private fun halt(v: WebView) {
        halted = true
        if (WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER)) {
            WebViewCompat.removeWebMessageListener(v, BridgeContract.NATIVE_OBJECT)
        }
        lastGoodUrl = null
        v.stopLoading()
        v.loadUrl(NavigationPolicy.HALTED_URL)
        v.clearHistory()
        v.visibility = View.GONE
        errorView.visibility = View.VISIBLE
    }

    /**
     * Exposes `window.ViberPitAndroid` through `addWebMessageListener`. Chromium injects it only into
     * frames whose origin matches [serverOrigin] (foreign iframes and foreign main frames never see it)
     * and reports each message's real source; [NativeBridge.accepts] re-checks origin + main frame.
     * Without WEB_MESSAGE_LISTENER there is no bridge at all and the SPA runs as plain web.
     * Called before the first load: the object reaches documents created after this call.
     */
    private fun attachBridge(bridge: NativeBridge, serverOrigin: String) {
        if (!WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER)) return
        WebViewCompat.addWebMessageListener(webView, BridgeContract.NATIVE_OBJECT, setOf(serverOrigin)) {
                _, message, sourceOrigin, isMainFrame, replyProxy ->
            if (halted || !bridge.accepts(sourceOrigin.toString(), isMainFrame)) return@addWebMessageListener
            pageProxy = replyProxy
            val data = message.data
            lifecycleScope.launch { bridge.handle(data)?.let { replyProxy.postMessage(it) } }
        }
    }

    /**
     * Tells the page a share is waiting (contract web method `shareReady`, no data: the web pulls it
     * with `pendingShare`). Does nothing before the page has spoken to the bridge; the web also pulls
     * on mount, so a missed nudge loses nothing.
     */
    fun nudgeShareReady() {
        // A proxy exists only where the listener was attached; the check keeps that explicit.
        if (halted || !WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER)) return
        pageProxy?.postMessage(NativeBridge.webCall(BridgeContract.WEB_SHARE_READY))
    }

    /**
     * Nudges the open page when this server has a pending share it has not been told about. A
     * share bound to another server is never this page's ([FileShareInbox.pending] checks origin).
     */
    private fun nudgeIfShareWaiting() {
        val server = origin ?: return
        lifecycleScope.launch {
            val share = try {
                shareInbox.pending(server)
            } catch (e: CancellationException) {
                throw e
            } catch (_: Exception) {
                null
            } ?: return@launch
            if (origin != server || pageProxy == null || nudgedShareId == share.id) return@launch
            nudgedShareId = share.id
            nudgeShareReady()
        }
    }

    /**
     * A background 401 (widget, push, voice) cleared this server's token while the page stayed
     * open: ask the page to re-run its handshake (`deviceTokenNeeded`) instead of waiting for the
     * next load, so the widget does not read "Sign in" under a live session. The web mints only
     * when the shell still has no token; throttled by [remint] so a failing mint is not retried
     * on every resume.
     */
    private fun nudgeIfTokenNeeded() {
        val server = origin ?: return
        if (halted || pageProxy == null) return
        lifecycleScope.launch {
            val gone = try {
                DeviceTokenStore.get(applicationContext).lookup(server) == TokenLookup.Absent
            } catch (e: CancellationException) {
                throw e
            } catch (_: Exception) {
                false
            }
            if (!gone || halted || origin != server || !remint.shouldRun(SystemClock.elapsedRealtime())) return@launch
            pageProxy?.postMessage(NativeBridge.webCall(BridgeContract.WEB_DEVICE_TOKEN_NEEDED))
        }
    }

    /** Mirrors [server]'s stored push state into the banner; asks for POST_NOTIFICATIONS on the first Active. */
    private fun observePush(server: String) {
        lifecycleScope.launch {
            pushRecords.state(server).collect { state ->
                pushState = state
                if (state == PushState.Active && needsNotificationPermission() && pushRecords.claimNotificationPrompt()) {
                    notificationPermission.launch(Manifest.permission.POST_NOTIFICATIONS)
                }
            }
        }
    }

    private fun needsNotificationPermission(): Boolean =
        Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
            checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED

    /**
     * Registers [server]'s push (before the handshake mints a token there is nothing to
     * authenticate with; [NativeBridge] calls back when it does). A push 401 cleared the token:
     * reload so this page's handshake mints a fresh one.
     */
    private fun registerPush(server: String) {
        if (pushJob?.isActive == true) return
        pushJob = lifecycleScope.launch {
            // Also runs with no token: register() then resets a stale Active record (a 401 from
            // revalidate cleared the token) and otherwise writes nothing.
            val hadToken = DeviceTokenStore.get(applicationContext).get(server) != null
            val state = pushRegistrar.register(server)
            if (hadToken && state == PushState.NeedsSignIn && !pushReloaded && !halted && origin == server) {
                pushReloaded = true
                webView.reload()
            }
        }
    }

    private fun grantMic(request: PermissionRequest) =
        request.grant(arrayOf(PermissionRequest.RESOURCE_AUDIO_CAPTURE))

    /** Applies [NavigationPolicy]; returns true when the URL should load in the WebView. */
    private fun route(url: String, mainFrame: Boolean): Boolean {
        val server = origin ?: return false
        return when (NavigationPolicy.decide(server, url)) {
            NavigationPolicy.Decision.InWebView -> true
            NavigationPolicy.Decision.CustomTab -> {
                // Off-origin subframes are blocked silently; only a main-frame navigation opens a tab.
                if (mainFrame) runCatching { CustomTabsIntent.Builder().build().launchUrl(this, Uri.parse(url)) }
                false
            }
            NavigationPolicy.Decision.Deny -> false
        }
    }

    companion object {
        private const val MENU_SWITCH = 1

        /** The non-exported `<activity-alias>` notification taps target (see the manifest). */
        const val NOTIFICATION_LINK = "com.viberpit.android.web.NotificationLink"
        const val EXTRA_ORIGIN = "com.viberpit.android.extra.ORIGIN"
        const val EXTRA_PATH = "com.viberpit.android.extra.PATH"

        /**
         * Opens [origin]'s SPA at [path] (validated with [NavigationPolicy.deepLink] before loading).
         * The activity is `singleTop`, so a tap while it is on top arrives in onNewIntent.
         */
        fun notificationIntent(context: Context, origin: String, path: String?): Intent =
            Intent().setClassName(context, NOTIFICATION_LINK)
                .putExtra(EXTRA_ORIGIN, origin)
                .putExtra(EXTRA_PATH, path)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP)

        /**
         * (origin, path) from a notification tap. Only honored on the non-exported
         * [NOTIFICATION_LINK] alias, so another app cannot steer the WebView through the exported
         * launcher entry; and not on a relaunch from Recents, which replays the old tap's extras.
         */
        fun notificationLink(intent: Intent?): Pair<String, String?>? {
            if (intent?.component?.className != NOTIFICATION_LINK) return null
            if (intent.flags and Intent.FLAG_ACTIVITY_LAUNCHED_FROM_HISTORY != 0) return null
            val linkOrigin = intent.getStringExtra(EXTRA_ORIGIN) ?: return null
            return linkOrigin to intent.getStringExtra(EXTRA_PATH)
        }
    }
}
