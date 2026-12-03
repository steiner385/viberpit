package com.viberpit.android.share

import android.content.Intent
import android.net.Uri
import android.text.SpannableString
import org.junit.Assert.assertEquals
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner

@RunWith(RobolectricTestRunner::class)
class ShareIntakeTest {
    private val own = "com.viberpit.android"
    private val photo = Uri.parse("content://com.android.providers.media.documents/document/image%3A1")

    private fun send(build: Intent.() -> Unit = {}) = Intent(Intent.ACTION_SEND).apply(build)

    private fun sendMultiple(uris: List<Uri>) =
        Intent(Intent.ACTION_SEND_MULTIPLE).putParcelableArrayListExtra(Intent.EXTRA_STREAM, ArrayList(uris))

    private fun read(intent: Intent) = ShareIntake.read(intent, own)

    @Test fun textAloneIsAccepted() {
        assertEquals(IntakeResult.Ok("hello", emptyList()), read(send { putExtra(Intent.EXTRA_TEXT, "hello") }))
    }

    @Test fun aCharSequenceTextIsTakenAsPlainText() {
        val spanned = SpannableString("bold words")
        spanned.setSpan(android.text.style.StyleSpan(1), 0, 4, 0)
        assertEquals(IntakeResult.Ok("bold words", emptyList()), read(send { putExtra(Intent.EXTRA_TEXT, spanned) }))
    }

    @Test fun oneStreamIsAccepted() {
        assertEquals(IntakeResult.Ok(null, listOf(photo)), read(send { putExtra(Intent.EXTRA_STREAM, photo) }))
    }

    @Test fun textAndStreamTogether() {
        val result = read(send {
            putExtra(Intent.EXTRA_TEXT, "look")
            putExtra(Intent.EXTRA_STREAM, photo)
        })
        assertEquals(IntakeResult.Ok("look", listOf(photo)), result)
    }

    @Test fun sendMultipleTakesTheList() {
        val uris = (1..5).map { Uri.parse("content://media/external/images/$it") }
        assertEquals(IntakeResult.Ok(null, uris), read(sendMultiple(uris)))
    }

    @Test fun aFileUriIsRefused() {
        val result = read(send { putExtra(Intent.EXTRA_STREAM, Uri.parse("file:///data/data/com.other/secret.png")) })
        assertEquals(IntakeResult.Refused(Refusal.UnsupportedUri), result)
    }

    @Test fun thisAppsOwnAuthorityIsRefused() {
        for (uri in listOf(
            "content://com.viberpit.android.x/files/a.png",
            "content://com.viberpit.android/a.png",
            "content://COM.VIBERPIT.ANDROID.x/a.png",
            // A user-qualified authority resolves to the same provider.
            "content://0@com.viberpit.android.x/a.png",
        )) {
            assertEquals(uri, IntakeResult.Refused(Refusal.UnsupportedUri), read(send { putExtra(Intent.EXTRA_STREAM, Uri.parse(uri)) }))
        }
        // A look-alike that is not ours is fine.
        val other = Uri.parse("content://com.viberpit.androidx/a.png")
        assertEquals(IntakeResult.Ok(null, listOf(other)), read(send { putExtra(Intent.EXTRA_STREAM, other) }))
    }

    @Test fun otherSchemesAndMissingAuthoritiesAreRefused() {
        for (uri in listOf("http://example.com/a.png", "content:///a.png", "android.resource://x/1", "CONTENT://media/a")) {
            assertEquals(uri, IntakeResult.Refused(Refusal.UnsupportedUri), read(send { putExtra(Intent.EXTRA_STREAM, Uri.parse(uri)) }))
        }
    }

    @Test fun anyBadUriInAListRefusesTheShare() {
        val uris = listOf(photo, Uri.parse("file:///sdcard/a.png"))
        assertEquals(IntakeResult.Refused(Refusal.UnsupportedUri), read(sendMultiple(uris)))
    }

    @Test fun sixUrisAreTooMany() {
        val uris = (1..6).map { Uri.parse("content://media/external/images/$it") }
        assertEquals(IntakeResult.Refused(Refusal.TooManyFiles), read(sendMultiple(uris)))
        val forty = (1..40).map { Uri.parse("content://media/external/images/$it") }
        assertEquals(IntakeResult.Refused(Refusal.TooManyFiles), read(sendMultiple(forty)))
    }

    @Test fun textOverTheLimitIsRefusedNotTruncated() {
        val atLimit = "a".repeat(ShareLimits.MAX_TEXT_CHARS)
        assertEquals(IntakeResult.Ok(atLimit, emptyList()), read(send { putExtra(Intent.EXTRA_TEXT, atLimit) }))
        val over = "a".repeat(100_001)
        assertEquals(IntakeResult.Refused(Refusal.TextTooLong), read(send { putExtra(Intent.EXTRA_TEXT, over) }))
        // The subject counts too.
        val joined = read(send {
            putExtra(Intent.EXTRA_SUBJECT, "Title")
            putExtra(Intent.EXTRA_TEXT, atLimit)
        })
        assertEquals(IntakeResult.Refused(Refusal.TextTooLong), joined)
    }

    @Test fun aStringInExtraStreamIsRefused() {
        val result = read(send { putExtra(Intent.EXTRA_STREAM, "content://media/external/images/1") })
        assertEquals(IntakeResult.Refused(Refusal.UnsupportedUri), result)
        val multiple = Intent(Intent.ACTION_SEND_MULTIPLE)
            .putStringArrayListExtra(Intent.EXTRA_STREAM, arrayListOf("content://media/external/images/1"))
        assertEquals(IntakeResult.Refused(Refusal.UnsupportedUri), read(multiple))
    }

    @Test fun subjectAndTextJoinOnce() {
        val result = read(send {
            putExtra(Intent.EXTRA_SUBJECT, "A great article")
            putExtra(Intent.EXTRA_TEXT, "https://example.com/a")
        })
        assertEquals(IntakeResult.Ok("A great article\nhttps://example.com/a", emptyList()), result)
    }

    @Test fun aSubjectAlreadyInTheTextIsNotRepeated() {
        val result = read(send {
            putExtra(Intent.EXTRA_SUBJECT, "A great article")
            putExtra(Intent.EXTRA_TEXT, "A great article https://example.com/a")
        })
        assertEquals(IntakeResult.Ok("A great article https://example.com/a", emptyList()), result)
    }

    @Test fun anotherActionIsNotAShare() {
        val view = Intent(Intent.ACTION_VIEW).putExtra(Intent.EXTRA_TEXT, "hi")
        assertEquals(IntakeResult.Refused(Refusal.NotAShareIntent), read(view))
        assertEquals(IntakeResult.Refused(Refusal.NotAShareIntent), read(Intent()))
    }

    @Test fun neitherTextNorStreamIsEmpty() {
        assertEquals(IntakeResult.Refused(Refusal.Empty), read(send()))
        assertEquals(IntakeResult.Refused(Refusal.Empty), read(send { putExtra(Intent.EXTRA_TEXT, "   ") }))
        assertEquals(IntakeResult.Refused(Refusal.Empty), read(send { putExtra(Intent.EXTRA_SUBJECT, "only a subject") }))
        assertEquals(IntakeResult.Refused(Refusal.Empty), read(sendMultiple(emptyList())))
        // Text of the wrong type is no text.
        assertEquals(IntakeResult.Refused(Refusal.Empty), read(send { putExtra(Intent.EXTRA_TEXT, 42) }))
    }
}
