package com.viberpit.android.share

import android.content.Intent
import android.net.Uri
import androidx.core.content.IntentCompat

/** Why a share was refused before anything was read. */
enum class Refusal { Empty, TooManyFiles, TextTooLong, UnsupportedUri, NotAShareIntent }

/** A validated share request: text and/or `content://` URIs, nothing read yet. */
sealed interface IntakeResult {
    data class Ok(val text: String?, val uris: List<Uri>) : IntakeResult

    data class Refused(val reason: Refusal) : IntakeResult
}

/**
 * Turns a share intent from any app into a request, or a refusal. Everything in it is untrusted:
 * every extra is read through a typed getter, text is length-checked (never truncated), and only
 * `content://` URIs of another app's provider are accepted (never `file://`, never this app's own
 * providers, which another app could otherwise make us read on its behalf).
 */
object ShareIntake {
    fun read(intent: Intent, ownPackage: String): IntakeResult = try {
        readUnchecked(intent, ownPackage)
    } catch (_: RuntimeException) {
        // A malformed extras bundle (BadParcelableException and friends) is not a share we can take.
        IntakeResult.Refused(Refusal.NotAShareIntent)
    }

    private fun readUnchecked(intent: Intent, ownPackage: String): IntakeResult {
        val action = intent.action
        if (action != Intent.ACTION_SEND && action != Intent.ACTION_SEND_MULTIPLE) return IntakeResult.Refused(Refusal.NotAShareIntent)

        val uris: List<Uri> = when {
            !intent.hasExtra(Intent.EXTRA_STREAM) -> emptyList()
            action == Intent.ACTION_SEND ->
                listOf(IntentCompat.getParcelableExtra(intent, Intent.EXTRA_STREAM, Uri::class.java) ?: return unsupported())
            else -> {
                val list: List<*> = IntentCompat.getParcelableArrayListExtra(intent, Intent.EXTRA_STREAM, Uri::class.java)
                    ?: return unsupported()
                // Before API 34 the typed getter does not check the elements: do it here.
                list.map { it as? Uri ?: return unsupported() }
            }
        }
        if (uris.size > ShareLimits.MAX_FILES) return IntakeResult.Refused(Refusal.TooManyFiles)
        if (!uris.all { readable(it, ownPackage) }) return unsupported()

        // Lengths are checked on the CharSequence, before a (possibly huge) toString().
        val body = intent.getCharSequenceExtra(Intent.EXTRA_TEXT)
        val subject = intent.getCharSequenceExtra(Intent.EXTRA_SUBJECT)
        if ((body?.length ?: 0) > ShareLimits.MAX_TEXT_CHARS || (subject?.length ?: 0) > ShareLimits.MAX_TEXT_CHARS) {
            return IntakeResult.Refused(Refusal.TextTooLong)
        }
        val text = body?.toString()?.takeIf { it.isNotBlank() }?.let { t ->
            val s = subject?.toString()?.trim()
            if (s.isNullOrEmpty() || t.contains(s)) t else "$s\n$t"
        }
        if (text != null && text.length > ShareLimits.MAX_TEXT_CHARS) return IntakeResult.Refused(Refusal.TextTooLong)

        if (text == null && uris.isEmpty()) return IntakeResult.Refused(Refusal.Empty)
        return IntakeResult.Ok(text, uris)
    }

    private fun unsupported() = IntakeResult.Refused(Refusal.UnsupportedUri)

    /** A `content://` URI whose provider is not this app's (a `<user>@` prefix names the same provider). */
    private fun readable(uri: Uri, ownPackage: String): Boolean {
        if (uri.scheme != "content") return false
        val authority = uri.authority?.substringAfterLast('@')?.substringBefore(':')?.lowercase()
        if (authority.isNullOrEmpty()) return false
        val own = ownPackage.lowercase()
        return authority != own && !authority.startsWith("$own.")
    }
}
