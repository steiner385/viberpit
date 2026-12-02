package com.viberpit.android.ui

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.material3.Button
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.dp
import com.viberpit.android.server.SavedServer
import com.viberpit.android.server.ServerProbe
import com.viberpit.android.server.ServerProbe.ProbeResult
import com.viberpit.android.server.ServerUrl
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

@Composable
fun ServerPickerScreen(
    saved: List<SavedServer>,
    debug: Boolean,
    onSelect: (SavedServer) -> Unit,
    onRemove: (SavedServer) -> Unit,
    onConnect: (SavedServer) -> Unit,
    modifier: Modifier = Modifier,
    probe: (String) -> ProbeResult = ServerProbe::probe,
) {
    var input by remember { mutableStateOf("") }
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
            when (result) {
                // NeedsSignIn is reachable but gated: sign-in happens inside the web view.
                is ProbeResult.Ok, ProbeResult.NeedsSignIn -> onConnect(SavedServer(origin, labelFor(origin)))
                ProbeResult.NotViberPit -> error = "That address responded, but it is not a ViberPit server."
                is ProbeResult.Unreachable -> error = "Could not reach the server: ${result.message}"
            }
        }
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

private fun labelFor(origin: String): String = origin.substringAfter("://")
