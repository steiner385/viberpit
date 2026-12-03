package com.viberpit.android.ui

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalView
import androidx.compose.ui.text.AnnotatedString
import androidx.compose.ui.text.SpanStyle
import androidx.compose.ui.text.buildAnnotatedString
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.withStyle
import androidx.compose.ui.unit.dp
import com.viberpit.android.server.SavedServer
import com.viberpit.android.server.ServerProbe
import com.viberpit.android.server.ServerProbe.ProbeResult
import com.viberpit.android.server.ServerUrl
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

/** An add-server link ([com.viberpit.android.server.ConnectLink]) waiting on the user. */
sealed interface LinkPrompt {
    /** "Add [origin]?" — nothing is saved until "Add"; [error] is the last probe's refusal. */
    data class Confirm(
        val origin: String,
        val checking: Boolean = false,
        val error: String? = null,
    ) : LinkPrompt

    /** The link was refused before anything ran; [message] is the parser's copy. */
    data class Refused(val message: String) : LinkPrompt
}

/** The probe verdict every add path shares: null when the origin may be saved, else the copy to show. */
internal fun probeRefusal(result: ProbeResult): String? = when (result) {
    // NeedsSignIn is reachable but gated: sign-in happens inside the web view.
    is ProbeResult.Ok, ProbeResult.NeedsSignIn -> null
    ProbeResult.NotViberPit -> "That address responded, but it is not a ViberPit server."
    is ProbeResult.Unreachable -> "Could not reach the server: ${result.message}"
}

@Composable
fun ServerPickerScreen(
    saved: List<SavedServer>,
    debug: Boolean,
    onSelect: (SavedServer) -> Unit,
    onRemove: (SavedServer) -> Unit,
    onConnect: (SavedServer) -> Unit,
    modifier: Modifier = Modifier,
    probe: (String) -> ProbeResult = ServerProbe::probe,
    /** The address field's starting text (a link's origin). */
    prefill: String = "",
    linkPrompt: LinkPrompt? = null,
    /** The server in use, named in the link question so adding is not mistaken for switching. */
    activeOrigin: String? = null,
    onLinkAdd: () -> Unit = {},
    onLinkDismiss: () -> Unit = {},
) {
    var input by remember(prefill) { mutableStateOf(prefill) }
    var checking by remember { mutableStateOf(false) }
    var error by remember { mutableStateOf<String?>(null) }
    val scope = rememberCoroutineScope()

    fun connect() {
        error = null
        val origin = ServerUrl.normalize(input, debug).getOrElse {
            error = it.message
            return
        }
        checking = true
        scope.launch {
            val result = withContext(Dispatchers.IO) { probe(origin) }
            checking = false
            error = probeRefusal(result)
            if (error == null) onConnect(SavedServer(origin, labelFor(origin)))
        }
    }

    when (linkPrompt) {
        null -> Unit
        is LinkPrompt.Confirm -> ConfirmLinkDialog(linkPrompt, activeOrigin, onLinkAdd, onLinkDismiss)
        is LinkPrompt.Refused -> AlertDialog(
            onDismissRequest = onLinkDismiss,
            title = { Text("Can't add this server") },
            text = { Text(linkPrompt.message) },
            confirmButton = { TextButton(onClick = onLinkDismiss) { Text("OK") } },
        )
    }

    Column(
        modifier = modifier.fillMaxSize().padding(24.dp),
        verticalArrangement = Arrangement.spacedBy(12.dp),
    ) {
        Text("Connect to ViberPit", style = MaterialTheme.typography.headlineSmall)
        Text(
            "Enter the address of your ViberPit server, for example viberpit.your-tailnet.ts.net.",
            style = MaterialTheme.typography.bodyMedium,
        )
        OutlinedTextField(
            value = input,
            onValueChange = { input = it },
            label = { Text("Server address") },
            singleLine = true,
            isError = error != null,
            supportingText = { error?.let { Text(it) } },
            modifier = Modifier.fillMaxWidth(),
        )
        Button(onClick = ::connect, enabled = !checking && input.isNotBlank()) {
            Text(if (checking) "Checking..." else "Connect")
        }

        if (saved.isNotEmpty()) {
            Text("Saved servers", style = MaterialTheme.typography.titleMedium)
            LazyColumn(verticalArrangement = Arrangement.spacedBy(4.dp)) {
                items(saved, key = { it.origin }) { server ->
                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        horizontalArrangement = Arrangement.SpaceBetween,
                    ) {
                        TextButton(onClick = { onSelect(server) }) {
                            Text("${server.label}  (${server.origin})")
                        }
                        TextButton(onClick = { onRemove(server) }) { Text("Remove") }
                    }
                }
            }
        }
    }
}

/**
 * The origin with the part of its host that decides who owns it — the last two labels, or the
 * whole host for an IP address or a single label — in bold, so `viberpit.tail1234.ts.net.evil.example`
 * reads as evil.example's. Scheme and port stay visible around it.
 */
internal fun originEmphasis(origin: String): AnnotatedString {
    val hostStart = origin.indexOf("://").let { if (it < 0) 0 else it + 3 }
    val hostEnd = if (origin.startsWith("[", hostStart)) {
        origin.indexOf(']', hostStart).let { if (it < 0) origin.length else it + 1 }
    } else {
        origin.indexOf(':', hostStart).let { if (it < 0) origin.length else it }
    }
    val host = origin.substring(hostStart, hostEnd)
    val labels = host.split('.')
    val isIp = host.startsWith("[") || labels.all { it.isNotEmpty() && it.all(Char::isDigit) }
    val ownerStart = if (isIp || labels.size <= 2) hostStart else hostEnd - labels.takeLast(2).joinToString(".").length
    return buildAnnotatedString {
        append(origin.substring(0, ownerStart))
        withStyle(SpanStyle(fontWeight = FontWeight.Bold)) { append(origin.substring(ownerStart, hostEnd)) }
        append(origin.substring(hostEnd))
    }
}

/**
 * Tapjacking guard: while another app's window covers the dialog, its window drops touches, so an
 * overlay cannot steer a tap onto "Add". Set on the dialog window's root view, which filters
 * before anything inside it sees the touch.
 */
@Composable
private fun FilterObscuredTouches() {
    val root = LocalView.current.rootView
    DisposableEffect(root) {
        root.filterTouchesWhenObscured = true
        onDispose { }
    }
}

/** The full origin, scheme and port included, so the user sees exactly what would be saved. */
@Composable
private fun ConfirmLinkDialog(prompt: LinkPrompt.Confirm, activeOrigin: String?, onAdd: () -> Unit, onCancel: () -> Unit) {
    AlertDialog(
        onDismissRequest = { if (!prompt.checking) onCancel() },
        title = {
            FilterObscuredTouches()
            Text(buildAnnotatedString { append("Add "); append(originEmphasis(prompt.origin)); append("?") })
        },
        text = {
            Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                if (activeOrigin != null && activeOrigin != prompt.origin) {
                    Text("You're using $activeOrigin. Adding doesn't switch until you choose it.")
                }
                prompt.error?.let { Text(it, color = MaterialTheme.colorScheme.error) }
            }
        },
        confirmButton = {
            TextButton(onClick = onAdd, enabled = !prompt.checking) { Text(if (prompt.checking) "Checking..." else "Add") }
        },
        dismissButton = { TextButton(onClick = onCancel, enabled = !prompt.checking) { Text("Cancel") } },
    )
}

internal fun labelFor(origin: String): String = origin.substringAfter("://")
