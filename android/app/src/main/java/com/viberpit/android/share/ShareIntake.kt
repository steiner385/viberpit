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
        val t = body?.toString()?.takeIf { it.isNotBlank() }
        val s = subject?.toString()?.trim()
        // Both are capped above, and the search is linear: no O(n·m) work on hostile input.
        val text = if (t == null || s.isNullOrEmpty() || contains(t, s)) {
            t
        } else {
            if (s.length + 1 + t.length > ShareLimits.MAX_TEXT_CHARS) return IntakeResult.Refused(Refusal.TextTooLong)
            "$s\n$t"
        }

        if (text == null && uris.isEmpty()) return IntakeResult.Refused(Refusal.Empty)
        return IntakeResult.Ok(text, uris)
    }

    /**
     * Whether [text] contains [pattern], in O(n + m) (Knuth–Morris–Pratt). `String.contains` is a
     * naive search: a crafted subject and text make it quadratic.
     */
    internal fun contains(text: CharSequence, pattern: CharSequence): Boolean {
        if (pattern.isEmpty()) return true
        if (pattern.length > text.length) return false
        val fallback = IntArray(pattern.length)
        var k = 0
        for (i in 1 until pattern.length) {
            val c = pattern[i]
            while (k > 0 && c != pattern[k]) k = fallback[k - 1]
            if (c == pattern[k]) k++
            fallback[i] = k
        }
        k = 0
        for (i in 0 until text.length) {
            val c = text[i]
            while (k > 0 && c != pattern[k]) k = fallback[k - 1]
            if (c == pattern[k]) k++
            if (k == pattern.length) return true
        }
        return false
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
