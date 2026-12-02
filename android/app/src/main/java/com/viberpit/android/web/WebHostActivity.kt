package com.viberpit.android.web

import android.Manifest
import android.annotation.SuppressLint
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Bundle
import android.os.Message
import android.view.Menu
import android.view.MenuItem
import android.webkit.PermissionRequest
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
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
import com.viberpit.android.server.ServerStore
import com.viberpit.android.server.ServerUrl
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch

/** Hosts the chosen server's own SPA, locked to that origin (see [NavigationPolicy]). */
class WebHostActivity : ComponentActivity() {
    private lateinit var webView: WebView
    private var origin: String? = null
    private var pendingMic: PermissionRequest? = null
    private val fileChooser = FileChooser(this)

    private val micPermission = registerForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
        val request = pendingMic ?: return@registerForActivityResult
        pendingMic = null
        if (granted) grantMic(request) else request.deny()
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        webView = WebView(this)
        setContentView(webView)
        configure(webView)
        onBackPressedDispatcher.addCallback(
            this,
            object : OnBackPressedCallback(true) {
                override fun handleOnBackPressed() {
                    if (webView.canGoBack()) webView.goBack() else finish()
                }
            },
        )
        lifecycleScope.launch {
            val active = ServerStore.get(applicationContext).active.first()
            // Re-validate: a stored http origin must still pass the cleartext rules.
            val blessed = active?.let { ServerUrl.normalize(it.origin, BuildConfig.DEBUG).getOrNull() }
            if (blessed == null) {
                openPicker()
                return@launch
            }
            origin = blessed
            title = active.label
            if (savedInstanceState == null) webView.loadUrl(blessed) else webView.restoreState(savedInstanceState)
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
                !route(request.url.toString())
        }
        view.webChromeClient = object : WebChromeClient() {
            override fun onCreateWindow(v: WebView, isDialog: Boolean, isUserGesture: Boolean, resultMsg: Message): Boolean {
                // target=_blank / window.open: the URL arrives only on a throwaway WebView.
                val probe = WebView(v.context)
                probe.webViewClient = object : WebViewClient() {
                    override fun shouldOverrideUrlLoading(p: WebView, request: WebResourceRequest): Boolean {
                        val url = request.url.toString()
                        if (route(url)) v.loadUrl(url)
                        p.destroy()
                        return true
                    }
                }
                (resultMsg.obj as WebView.WebViewTransport).webView = probe
                resultMsg.sendToTarget()
                return true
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

    private fun grantMic(request: PermissionRequest) =
        request.grant(arrayOf(PermissionRequest.RESOURCE_AUDIO_CAPTURE))

    /** Applies [NavigationPolicy]; returns true when the URL should load in the WebView. */
    private fun route(url: String): Boolean {
        val server = origin ?: return false
        return when (NavigationPolicy.decide(server, url)) {
            NavigationPolicy.Decision.InWebView -> true
            NavigationPolicy.Decision.CustomTab -> {
                runCatching { CustomTabsIntent.Builder().build().launchUrl(this, Uri.parse(url)) }
                false
            }
            NavigationPolicy.Decision.Deny -> false
        }
    }

    private companion object {
        const val MENU_SWITCH = 1
    }
}
