package com.viberpit.android

import android.content.Intent
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.compose.material3.MaterialTheme
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.collectAsState
import androidx.compose.ui.Modifier
import androidx.compose.foundation.layout.systemBarsPadding
import com.viberpit.android.server.ServerStore
import com.viberpit.android.ui.ServerPickerScreen
import com.viberpit.android.web.WebHostActivity
import kotlinx.coroutines.launch

class MainActivity : ComponentActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val store = ServerStore.get(applicationContext)
        setContent {
            MaterialTheme {
                val scope = rememberCoroutineScope()
                val active by store.active.collectAsState(initial = null)
                val saved by store.servers.collectAsState(initial = emptyList())
                val current = active
                if (current == null) {
                    ServerPickerScreen(
                        saved = saved,
                        debug = BuildConfig.DEBUG,
                        onSelect = { server -> scope.launch { store.setActive(server.origin) } },
                        onRemove = { server -> scope.launch { store.remove(server.origin) } },
                        onConnect = { server ->
                            scope.launch {
                                store.add(server.origin, server.label)
                                store.setActive(server.origin)
                            }
                        },
                        modifier = Modifier.systemBarsPadding(),
                    )
                } else {
                    // A server is chosen: hand over to the origin-locked WebView host.
                    LaunchedEffect(current.origin) {
                        startActivity(Intent(this@MainActivity, WebHostActivity::class.java))
                        finish()
                    }
                }
            }
        }
    }
}
