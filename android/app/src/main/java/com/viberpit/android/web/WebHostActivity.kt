package com.viberpit.android.web

import android.Manifest
import android.annotation.SuppressLint
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.Message
import android.os.SystemClock
import android.view.View
import android.widget.FrameLayout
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
import androidx.lifecycle.lifecycleScope
import androidx.webkit.WebSettingsCompat
import androidx.webkit.WebViewFeature
import com.viberpit.android.BuildConfig
import com.viberpit.android.MainActivity
import com.viberpit.android.auth.DeviceAuth
import com.viberpit.android.auth.DeviceTokenStore
import com.viberpit.android.bridge.BridgeContract
import com.viberpit.android.bridge.NativeBridge
import com.viberpit.android.server.ServerStore
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicReference

/** Hosts the chosen server's own SPA, locked to that origin (see [NavigationPolicy]). */
class WebHostActivity : ComponentActivity() {
    private lateinit var webView: WebView
    // Volatile: the bridge's origin check reads these from the JavaBridge thread.
    @Volatile private var origin: String? = null
    @Volatile private var halted = false
    @Volatile private var destroyed = false

    /** The last main-frame URL onPageStarted saw; set before any policy decision. */
    @Volatile private var startedUrl: String? = null
    private var pendingMic: PermissionRequest? = null
    private var lastGoodUrl: String? = null
    private val governor = RedirectGovernor()
    private var bridge: NativeBridge? = null
    private var bridgeAttached = false
    private val mainHandler = Handler(Looper.getMainLooper())
    private lateinit var errorView: TextView
    private val fileChooser = FileChooser(this)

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
        setContentView(FrameLayout(this).apply {
            addView(webView)
            addView(errorView)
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
            origin = blessed
            title = active.label
            val tokens = DeviceTokenStore.get(applicationContext)
            // Before the first load: a token revoked server-side is dropped here, so this load's
            // web handshake sees hasDeviceToken() == "false" and mints a fresh one.
            DeviceAuth(tokens).revalidate(blessed)
            bridge = NativeBridge(blessed, tokens, ::pageUrlForBridge)
            // Attached before the first load (it only reaches documents created after this call);
            // onPageStarted detaches it as soon as a main frame leaves the origin.
            setBridgeAttached(true)
            if (savedInstanceState == null) {
                webView.loadUrl(blessed)
            } else {
                val history = webView.restoreState(savedInstanceState)
                val urls = history?.let { h -> (0 until h.size).mapNotNull { h.getItemAtIndex(it).url } }
                if (urls == null || !NavigationPolicy.historyStaysOnOrigin(blessed, urls)) webView.loadUrl(blessed)
            }
        }
    }

    override fun onSaveInstanceState(outState: Bundle) {
        super.onSaveInstanceState(outState)
        webView.saveState(outState)
    }

    override fun onDestroy() {
        destroyed = true
        setBridgeAttached(false)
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

            // Background thread. Off-origin main frames get an empty body, so the document that
            // onPageStarted then bounces has no script that could call the bridge first.
            override fun shouldInterceptRequest(v: WebView, request: WebResourceRequest): WebResourceResponse? =
                if (NavigationPolicy.blanksRequest(origin, request.url.toString(), request.isForMainFrame)) {
                    WebResourceResponse("text/plain", "utf-8", 403, "Forbidden", emptyMap(), ByteArrayInputStream(ByteArray(0)))
                } else {
                    null
                }

            // Backstop: shouldOverrideUrlLoading is skipped for POST redirects, loadUrl and restoreState.
            override fun onPageStarted(v: WebView, url: String, favicon: android.graphics.Bitmap?) {
                startedUrl = url // first: the bridge refuses calls from here on unless this is on-origin
                pendingMic?.deny() // a mic prompt belongs to the page that asked
                pendingMic = null
                when (NavigationPolicy.onMainFrameStart(origin, url, halted)) {
                    NavigationPolicy.PageStart.Accept -> {
                        if (!halted) lastGoodUrl = url
                        setBridgeAttached(!halted)
                        return
                    }
                    NavigationPolicy.PageStart.Stop -> {
                        setBridgeAttached(false)
                        v.stopLoading()
                        return
                    }
                    NavigationPolicy.PageStart.Bounce -> {
                        setBridgeAttached(false)
                        v.stopLoading()
                    }
                }
                val server = origin ?: return
                val step = governor.onBounce(SystemClock.elapsedRealtime())
                if (step.openTab) route(url, true)
                when (step.action) {
                    // Both recoveries load the server origin, so the next document may carry the bridge.
                    RedirectGovernor.Action.RecoverLastGood -> {
                        setBridgeAttached(true)
                        v.loadUrl(NavigationPolicy.recoveryUrl(server, lastGoodUrl))
                    }
                    RedirectGovernor.Action.Root -> {
                        lastGoodUrl = null
                        setBridgeAttached(true)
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
        lastGoodUrl = null
        setBridgeAttached(false)
        v.stopLoading()
        v.loadUrl(NavigationPolicy.HALTED_URL)
        v.clearHistory()
        v.visibility = View.GONE
        errorView.visibility = View.VISIBLE
    }

    /**
     * Adds/removes `window.ViberPitAndroid`. Either change reaches only documents created after it,
     * so this is the coarse gate; [pageUrlForBridge] is the per-call one. UI thread only.
     */
    private fun setBridgeAttached(on: Boolean) {
        val b = bridge ?: return
        if (on == bridgeAttached) return
        if (on) webView.addJavascriptInterface(b, BridgeContract.NATIVE_OBJECT)
        else webView.removeJavascriptInterface(BridgeContract.NATIVE_OBJECT)
        bridgeAttached = on
    }

    /**
     * The URL the bridge checks, called on the JavaBridge thread. Null (bridge no-ops) unless the
     * host is live, not halted, the last main-frame start was on-origin, and the WebView's own
     * committed URL — read on the UI thread, which WebView requires — is returned for the check.
     */
    private fun pageUrlForBridge(): String? {
        if (halted || destroyed) return null
        val server = origin ?: return null
        val started = startedUrl ?: return null
        if (!NavigationPolicy.isSameOrigin(server, started)) return null
        if (Looper.myLooper() == Looper.getMainLooper()) return webView.url
        val url = AtomicReference<String?>()
        val done = CountDownLatch(1)
        val posted = mainHandler.post {
            try {
                if (!destroyed) url.set(webView.url)
            } finally {
                done.countDown()
            }
        }
        if (!posted || !done.await(BRIDGE_URL_TIMEOUT_MS, TimeUnit.MILLISECONDS)) return null
        return url.get()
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

    private companion object {
        const val MENU_SWITCH = 1
        const val BRIDGE_URL_TIMEOUT_MS = 1_000L
    }
}
