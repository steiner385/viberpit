package com.viberpit.android.server

import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test

class ServerProbeTest {
    private lateinit var server: MockWebServer

    @Before fun setUp() {
        server = MockWebServer()
        server.start()
    }

    @After fun tearDown() {
        runCatching { server.shutdown() }
    }

    private fun origin() = server.url("/").toString().trimEnd('/')

    private fun json(body: String) =
        MockResponse().setHeader("Content-Type", "application/json").setBody(body)

    @Test fun okWithNativeApp() {
        server.enqueue(
            json("""{"engines":[],"nativeApp":{"apiLevel":3,"deviceTokens":true,"deviceTokenMaxDays":90}}"""),
        )
        assertEquals(ServerProbe.ProbeResult.Ok(apiLevel = 3, deviceTokens = true), ServerProbe.probe(origin()))
        assertEquals("/api/config", server.takeRequest().path)
    }

    @Test fun okWithoutNativeApp() {
        server.enqueue(json("""{"engines":["claude"]}"""))
        assertEquals(ServerProbe.ProbeResult.Ok(apiLevel = null, deviceTokens = false), ServerProbe.probe(origin()))
    }

    @Test fun nonIntegerApiLevelIsAbsent() {
        server.enqueue(json("""{"engines":[],"nativeApp":{"apiLevel":"3","deviceTokens":true}}"""))
        assertEquals(ServerProbe.ProbeResult.Ok(apiLevel = null, deviceTokens = true), ServerProbe.probe(origin()))
    }

    @Test fun unauthorizedNeedsSignIn() {
        server.enqueue(MockResponse().setResponseCode(401))
        assertEquals(ServerProbe.ProbeResult.NeedsSignIn, ServerProbe.probe(origin()))
    }

    @Test fun forbiddenNeedsSignIn() {
        server.enqueue(MockResponse().setResponseCode(403))
        assertEquals(ServerProbe.ProbeResult.NeedsSignIn, ServerProbe.probe(origin()))
    }

    @Test fun redirectToLoginNeedsSignIn() {
        server.enqueue(MockResponse().setResponseCode(302).setHeader("Location", "/login"))
        assertEquals(ServerProbe.ProbeResult.NeedsSignIn, ServerProbe.probe(origin()))
    }

    @Test fun crossOriginRedirectIsNotFollowed() {
        server.enqueue(MockResponse().setResponseCode(302).setHeader("Location", "http://evil.example/api/config"))
        val result = ServerProbe.probe(origin())
        assertTrue("got $result", result == ServerProbe.ProbeResult.NeedsSignIn)
        assertEquals(1, server.requestCount)
    }

    @Test fun htmlIsNotViberPit() {
        server.enqueue(
            MockResponse().setHeader("Content-Type", "text/html").setBody("<html>hi</html>"),
        )
        assertEquals(ServerProbe.ProbeResult.NotViberPit, ServerProbe.probe(origin()))
    }

    @Test fun jsonWithoutEnginesIsNotViberPit() {
        server.enqueue(json("""{"hello":"world"}"""))
        assertEquals(ServerProbe.ProbeResult.NotViberPit, ServerProbe.probe(origin()))
    }

    @Test fun connectionRefusedIsUnreachable() {
        val dead = origin()
        server.shutdown()
        val result = ServerProbe.probe(dead)
        assertTrue("got $result", result is ServerProbe.ProbeResult.Unreachable)
        assertTrue((result as ServerProbe.ProbeResult.Unreachable).message.isNotBlank())
    }
}
