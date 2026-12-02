package com.viberpit.android.ui

import android.content.ActivityNotFoundException
import android.content.Context
import android.content.Intent
import androidx.core.net.toUri
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.dp
import com.viberpit.android.push.PushBanner
import com.viberpit.android.push.PushState

/**
 * Says why this server's notifications don't reach the phone (Plan 2 review focus 4: never
 * silently). Renders nothing while push is [PushState.Active] or not yet known.
 */
@Composable
fun PushStatusBanner(
    state: PushState?,
    onGetNtfy: () -> Unit,
    onTryAgain: () -> Unit,
    onDismiss: () -> Unit,
    modifier: Modifier = Modifier,
) {
    val text = PushBanner.text(state) ?: return
    Surface(color = MaterialTheme.colorScheme.secondaryContainer, modifier = modifier.fillMaxWidth()) {
        Column(Modifier.padding(horizontal = 16.dp, vertical = 8.dp)) {
            Text(text, style = MaterialTheme.typography.bodyMedium)
            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.End) {
                if (PushBanner.offersNtfy(state)) TextButton(onClick = onGetNtfy) { Text(PushBanner.GET_NTFY) }
                if (PushBanner.offersRetry(state)) TextButton(onClick = onTryAgain) { Text(PushBanner.TRY_AGAIN) }
                TextButton(onClick = onDismiss) { Text("Dismiss") }
            }
        }
    }
}

/** Opens ntfy's Play Store page, falling back to the web listing when no store app is installed. */
fun openNtfyListing(context: Context) {
    val id = PushBanner.NTFY_PACKAGE
    try {
        context.startActivity(Intent(Intent.ACTION_VIEW, "market://details?id=$id".toUri()))
    } catch (_: ActivityNotFoundException) {
        runCatching {
            context.startActivity(Intent(Intent.ACTION_VIEW, "https://play.google.com/store/apps/details?id=$id".toUri()))
        }
    }
}
