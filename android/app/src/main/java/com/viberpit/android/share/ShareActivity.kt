package com.viberpit.android.share

import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Bundle
import android.provider.OpenableColumns
import android.widget.Toast
import androidx.activity.ComponentActivity
import androidx.core.net.toUri
import androidx.lifecycle.lifecycleScope
import com.viberpit.android.MainActivity
import com.viberpit.android.R
import com.viberpit.android.auth.DeviceApi
import com.viberpit.android.auth.DeviceAuth
import com.viberpit.android.auth.DeviceTokenStore
import com.viberpit.android.auth.TokenLookup
import com.viberpit.android.server.ServerStore
import com.viberpit.android.web.WebHostActivity
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.io.FileNotFoundException
import java.io.InputStream

/** Everything the share target reaches outside its own class; [ShareActivity.runtime] swaps it in tests. */
interface ShareRuntime {
    val servers: ServerStore
    val tokens: DeviceTokenStore
    val inbox: FileShareInbox

    /** `nativeApp.share` of [origin]'s config: false when it is readable without it, null when unknown. */
    suspend fun serverTakesShares(origin: String): Boolean?
}

private class AndroidShareRuntime(context: Context) : ShareRuntime {
    private val app = context.applicationContext
    override val servers: ServerStore get() = ServerStore.get(app)
    override val tokens: DeviceTokenStore get() = DeviceTokenStore.get(app)
    override val inbox: FileShareInbox get() = FileShareInbox.get(app)

    override suspend fun serverTakesShares(origin: String): Boolean? = DeviceApi(DeviceAuth(tokens)).nativeAppFlag(origin, "share")
}

/**
 * The share target (exported: any app can send to it, so everything it receives is untrusted;
 * [ShareIntake] validates it). Translucent with no UI of its own: it copies the shared text and
 * images into the active server's pending share ([FileShareInbox]) and opens the app, whose page
 * pulls the share over the bridge. It never hands data to the page itself.
 */
class ShareActivity : ComponentActivity() {
    /** What the share came to; decided off the main thread, shown on it. */
    private sealed interface Outcome {
        data class Refused(val reason: Refusal) : Outcome
        data object NoServer : Outcome
        data object SignIn : Outcome
        data class ServerTooOld(val origin: String) : Outcome
        data class NothingUsable(val offered: Int) : Outcome
        data class Stored(val skipped: Int) : Outcome
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        // The read grant lasts while this activity lives; nothing is persisted from it.
        lifecycleScope.launch {
            // Parsing, the token (Keystore), the config read and the copy all stay off the main thread.
            val outcome = try {
                withContext(Dispatchers.IO) { decide() }
            } catch (e: CancellationException) {
                throw e
            } catch (_: Exception) {
                null
            }
            show(outcome)
            finish()
        }
    }

    private suspend fun decide(): Outcome {
        val intake = when (val read = ShareIntake.read(intent, packageName)) {
            is IntakeResult.Refused -> return Outcome.Refused(read.reason)
            is IntakeResult.Ok -> read
        }
        val runtime = runtime(applicationContext)
        val origin = runtime.servers.active.first()?.origin ?: return Outcome.NoServer
        if (runtime.tokens.lookup(origin) == TokenLookup.Absent) return Outcome.SignIn
        // Only a readable config without the flag refuses; an unknown answer still shares.
        if (runtime.serverTakesShares(origin) == false) return Outcome.ServerTooOld(origin)
        val sources = intake.uris.map { uri -> displayName(uri) to { open(uri) } }
        return when (val result = runtime.inbox.put(origin, intake.text, sources)) {
            PutResult.NothingUsable -> Outcome.NothingUsable(intake.uris.size)
            is PutResult.Stored -> Outcome.Stored(result.skipped)
        }
    }

    private fun show(outcome: Outcome?) {
        when (outcome) {
            null -> toast(getString(R.string.share_failed))
            is Outcome.Refused -> toast(refusal(outcome.reason))
            Outcome.NoServer -> {
                toast(getString(R.string.share_no_server))
                startActivity(Intent(this, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
            }
            Outcome.SignIn -> toast(getString(R.string.share_sign_in))
            is Outcome.ServerTooOld -> toast(getString(R.string.share_update_server, outcome.origin.toUri().host ?: outcome.origin))
            is Outcome.NothingUsable -> toast(skipped(outcome.offered))
            is Outcome.Stored -> {
                if (outcome.skipped > 0) toast(skipped(outcome.skipped))
                // No extras: the page finds the share itself (pendingShare), bound to its origin.
                startActivity(
                    Intent(this, WebHostActivity::class.java)
                        .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP),
                )
            }
        }
    }

    private fun open(uri: Uri): InputStream = contentResolver.openInputStream(uri) ?: throw FileNotFoundException("no stream")

    /** The sender's `DISPLAY_NAME`, untrusted ([FileShareInbox] reduces it), or "" when it has none. */
    private fun displayName(uri: Uri): String = try {
        contentResolver.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)?.use { c ->
            if (c.moveToFirst() && !c.isNull(0)) c.getString(0) else null
        }.orEmpty()
    } catch (e: CancellationException) {
        throw e
    } catch (_: Exception) {
        ""
    }

    private fun skipped(count: Int): String = resources.getQuantityString(R.plurals.share_skipped, count, count)

    private fun refusal(reason: Refusal): String = when (reason) {
        Refusal.Empty -> getString(R.string.share_refused_empty)
        Refusal.TooManyFiles -> resources.getQuantityString(R.plurals.share_refused_too_many, ShareLimits.MAX_FILES, ShareLimits.MAX_FILES)
        Refusal.TextTooLong -> getString(R.string.share_refused_text_too_long)
        Refusal.UnsupportedUri, Refusal.NotAShareIntent -> getString(R.string.share_refused_unsupported)
    }

    private fun toast(text: String) = Toast.makeText(applicationContext, text, Toast.LENGTH_LONG).show()

    companion object {
        internal val defaultRuntime: (Context) -> ShareRuntime = ::AndroidShareRuntime

        @Volatile internal var runtime: (Context) -> ShareRuntime = defaultRuntime
    }
}
