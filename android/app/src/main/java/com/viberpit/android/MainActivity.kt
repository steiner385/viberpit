package com.viberpit.android

import android.content.Context
import android.content.Intent
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.compose.foundation.layout.systemBarsPadding
import androidx.compose.material3.MaterialTheme
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.ui.Modifier
import androidx.lifecycle.lifecycleScope
import com.viberpit.android.server.ConnectLink
import com.viberpit.android.server.SavedServer
import com.viberpit.android.server.ServerProbe
import com.viberpit.android.server.ServerProbe.ProbeResult
import com.viberpit.android.server.ServerStore
import com.viberpit.android.ui.LinkPrompt
import com.viberpit.android.ui.ServerPickerScreen
import com.viberpit.android.ui.labelFor
import com.viberpit.android.ui.probeRefusal
import com.viberpit.android.web.WebHostActivity
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.combine
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

/** Everything the picker reaches outside its own class; [MainActivity.runtime] swaps it in tests. */
interface PickerRuntime {
    val servers: ServerStore

    /** Blocking; called off the main thread. */
    fun probe(origin: String): ProbeResult
}

private class AndroidPickerRuntime(context: Context) : PickerRuntime {
    override val servers: ServerStore = ServerStore.get(context.applicationContext)

    override fun probe(origin: String): ProbeResult = ServerProbe.probe(origin)
}

/**
 * The server picker. Exported for one thing only: the `viberpit://connect?server=<origin>` link
 * (web Settings' QR code). That link is untrusted ([ConnectLink]); it only opens the picker with
 * the origin filled in and asks "Add <origin>?". Nothing is probed, saved or made active before
 * the user taps "Add", and "Add" never switches away from an active server.
 */
class MainActivity : ComponentActivity() {
    /** The pending link question, if any; while set, the picker stays up even with an active server. */
    private val prompt = MutableStateFlow<LinkPrompt?>(null)
    internal val linkPrompt: LinkPrompt? get() = prompt.value

    /** Came in through a link: hand over to the app's own task, not the sender's. */
    private var fromLink = false
    private var prefill = ""
    private lateinit var store: ServerStore

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val runtime = runtime(applicationContext)
        store = runtime.servers
        if (savedInstanceState?.getBoolean(KEY_LINK_READ) == true) {
            fromLink = true
            prefill = savedInstanceState.getString(KEY_PREFILL).orEmpty()
            prompt.value = restorePrompt(savedInstanceState)
        } else if (intent?.action == Intent.ACTION_VIEW) {
            fromLink = true
            prompt.value = ConnectLink.parse(intent.data, BuildConfig.DEBUG).fold(
                onSuccess = { origin ->
                    prefill = origin
                    LinkPrompt.Confirm(origin)
                },
                onFailure = { LinkPrompt.Refused(it.message ?: "That link could not be read.") },
            )
        }
        lifecycleScope.launch {
            // A server is chosen and no link question is open: hand over to the origin-locked WebView host.
            combine(store.active, prompt) { active, question -> active != null && question == null }.first { it }
            val host = Intent(this@MainActivity, WebHostActivity::class.java)
            if (fromLink) host.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP)
            startActivity(host)
            finish()
        }
        setContent {
            MaterialTheme {
                val active by store.active.collectAsState(initial = null)
                val saved by store.servers.collectAsState(initial = emptyList())
                val linkPrompt by prompt.collectAsState()
                val current = active
                if (current == null || linkPrompt != null) {
                    ServerPickerScreen(
                        saved = saved,
                        debug = BuildConfig.DEBUG,
                        onSelect = { server -> lifecycleScope.launch { store.setActive(server.origin) } },
                        onRemove = { server -> lifecycleScope.launch { store.remove(server.origin) } },
                        onConnect = { server -> lifecycleScope.launch { save(server, activate = true) } },
                        modifier = Modifier.systemBarsPadding(),
                        probe = runtime::probe,
                        prefill = prefill,
                        linkPrompt = linkPrompt,
                        activeOrigin = current?.origin,
                        onLinkAdd = ::confirmLink,
                        onLinkDismiss = ::dismissLink,
                    )
                }
            }
        }
    }

    /** "Add": probe, then save. The link's server becomes active only when it is the first one saved. */
    internal fun confirmLink() {
        val question = prompt.value as? LinkPrompt.Confirm ?: return
        if (question.checking) return
        prompt.value = question.copy(checking = true, error = null)
        val runtime = runtime(applicationContext)
        lifecycleScope.launch {
            val refusal = probeRefusal(withContext(Dispatchers.IO) { runtime.probe(question.origin) })
            if (refusal != null) {
                prompt.value = question.copy(error = refusal)
                return@launch
            }
            save(SavedServer(question.origin, labelFor(question.origin)), activate = store.servers.first().isEmpty())
            prompt.value = null
        }
    }

    internal fun dismissLink() {
        if ((prompt.value as? LinkPrompt.Confirm)?.checking == true) return
        prompt.value = null
    }

    /** The one save path, for a typed address and a link alike. */
    private suspend fun save(server: SavedServer, activate: Boolean) {
        store.add(server.origin, server.label)
        if (activate) store.setActive(server.origin)
    }

    override fun onSaveInstanceState(outState: Bundle) {
        super.onSaveInstanceState(outState)
        if (!fromLink) return
        outState.putBoolean(KEY_LINK_READ, true)
        outState.putString(KEY_PREFILL, prefill)
        when (val question = prompt.value) {
            null -> Unit
            // A probe in flight restarts as a fresh question: nothing was saved yet.
            is LinkPrompt.Confirm -> outState.putString(KEY_CONFIRM, question.origin)
            is LinkPrompt.Refused -> outState.putString(KEY_REFUSED, question.message)
        }
    }

    private fun restorePrompt(state: Bundle): LinkPrompt? {
        state.getString(KEY_CONFIRM)?.let { return LinkPrompt.Confirm(it) }
        return state.getString(KEY_REFUSED)?.let { LinkPrompt.Refused(it) }
    }

    companion object {
        private const val KEY_LINK_READ = "link_read"
        private const val KEY_PREFILL = "link_prefill"
        private const val KEY_CONFIRM = "link_confirm"
        private const val KEY_REFUSED = "link_refused"

        internal val defaultRuntime: (Context) -> PickerRuntime = { AndroidPickerRuntime(it) }

        @Volatile internal var runtime: (Context) -> PickerRuntime = defaultRuntime
    }
}
