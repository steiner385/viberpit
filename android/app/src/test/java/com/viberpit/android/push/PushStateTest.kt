package com.viberpit.android.push

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class PushStateTest {
    private val all = listOf(
        PushState.Active,
        PushState.NoDistributor,
        PushState.ServerHasNoPush,
        PushState.NeedsSignIn,
        PushState.Error("Couldn't reach the server."),
    )

    @Test fun encodeDecodeRoundTrips() {
        for (state in all) assertEquals(state, PushState.decode(PushState.encode(state)))
    }

    @Test fun unknownOrMissingDecodesToNull() {
        assertNull(PushState.decode(null))
        assertNull(PushState.decode(""))
        assertNull(PushState.decode("someday"))
    }

    @Test fun bannerCopyIsVerbatim() {
        assertEquals(
            "To get notifications, install a UnifiedPush app such as ntfy, then come back.",
            PushBanner.text(PushState.NoDistributor),
        )
        assertEquals(
            "This server hasn't enabled push notifications (VAPID key not set).",
            PushBanner.text(PushState.ServerHasNoPush),
        )
        assertEquals("Get ntfy", PushBanner.GET_NTFY)
    }

    @Test fun activeShowsNoBannerAndEveryOtherStateSaysWhy() {
        assertNull(PushBanner.text(PushState.Active))
        assertNull(PushBanner.text(null))
        for (state in all - PushState.Active) assertTrue("$state", !PushBanner.text(state).isNullOrBlank())
        assertTrue(PushBanner.text(PushState.Error("boom"))!!.contains("boom"))
    }

    @Test fun onlyNoDistributorOffersNtfy() {
        assertTrue(PushBanner.offersNtfy(PushState.NoDistributor))
        for (state in all - PushState.NoDistributor) assertFalse("$state", PushBanner.offersNtfy(state))
    }

    @Test fun onlyErrorsOfferTryAgain() {
        // A cancelled distributor picker is an Error: "Try again" re-runs registration without a cold start.
        assertEquals("Try again", PushBanner.TRY_AGAIN)
        assertTrue(PushBanner.offersRetry(PushState.Error("no push app was chosen.")))
        for (state in all.filter { it !is PushState.Error }) assertFalse("$state", PushBanner.offersRetry(state))
        assertFalse(PushBanner.offersRetry(null))
    }
}
