package com.viberpit.android.ui

import androidx.compose.ui.text.font.FontWeight
import org.junit.Assert.assertEquals
import org.junit.Test

/** The confirm dialog bolds the part of the host that decides who owns it (its last two labels). */
class OriginEmphasisTest {
    private fun emphasised(origin: String): String {
        val text = originEmphasis(origin)
        assertEquals("the whole origin is shown", origin, text.text)
        val span = text.spanStyles.single()
        assertEquals(FontWeight.Bold, span.item.fontWeight)
        return text.text.substring(span.start, span.end)
    }

    @Test fun aLookalikeTailnetPrefixShowsTheRealOwner() =
        assertEquals("evil.example", emphasised("https://viberpit.tail1234.ts.net.evil.example"))

    @Test fun thePortIsNotPartOfTheEmphasis() = assertEquals("ts.net", emphasised("https://x.tail1234.ts.net:8443"))

    @Test fun aTwoLabelHostIsEmphasisedWhole() = assertEquals("example.com", emphasised("https://example.com"))

    @Test fun anIpAddressIsEmphasisedWhole() {
        assertEquals("100.64.0.1", emphasised("http://100.64.0.1:8787"))
        assertEquals("10.0.2.2", emphasised("http://10.0.2.2:8787"))
        assertEquals("[::1]", emphasised("https://[::1]:8443"))
    }

    @Test fun aSingleLabelHostIsEmphasisedWhole() = assertEquals("localhost", emphasised("http://localhost:8941"))
}
