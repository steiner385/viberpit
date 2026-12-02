package com.viberpit.android.bridge

import android.webkit.JavascriptInterface
import com.viberpit.android.auth.DeviceToken
import com.viberpit.android.auth.TestTokenStores
import kotlinx.coroutines.runBlocking
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.lang.reflect.Modifier

/** The Kotlin half of the contract check; `web/src/native/contract.test.ts` is the other half. */
class BridgeContractTest {
    @get:Rule val tmp = TemporaryFolder()

    private val server = "https://edge.tail1234.ts.net"

    private val contract: JSONObject by lazy {
        val stream = checkNotNull(javaClass.classLoader?.getResourceAsStream("bridge-contract.json")) {
            "bridge-contract.json missing from the test classpath (copyBridgeContract task)"
        }
        JSONObject(stream.bufferedReader().use { it.readText() })
    }

    private val jsMethods by lazy {
        NativeBridge::class.java.declaredMethods
            .filter { it.isAnnotationPresent(JavascriptInterface::class.java) && Modifier.isPublic(it.modifiers) }
            .associateBy { it.name }
    }

    private fun bridge(url: String? = server) =
        NativeBridge(server, TestTokenStores.create(tmp.newFile("t.preferences_pb").also { it.delete() }), { url })

    @Test fun javascriptInterfaceMethodsMatchContractNames() {
        val expected = contract.getJSONObject("nativeMethods").keys().asSequence().toSet()
        assertEquals(expected, jsMethods.keys)
    }

    @Test fun parameterCountsMatchContract() {
        val methods = contract.getJSONObject("nativeMethods")
        for (name in methods.keys()) {
            assertEquals("arity of $name", methods.getJSONArray(name).length(), jsMethods.getValue(name).parameterCount)
        }
    }

    @Test fun bridgeVersionEqualsContractVersion() {
        assertEquals(contract.getInt("version").toString(), bridge().bridgeVersion())
        assertEquals(contract.getInt("version"), BridgeContract.VERSION)
    }

    @Test fun capabilitiesAreAnEmptyJsonListInPlanOne() {
        assertEquals("[]", bridge().capabilities())
    }

    @Test fun storeThenHasDeviceTokenOnTheServerOrigin() {
        val store = TestTokenStores.create(tmp.newFile("s.preferences_pb").also { it.delete() })
        val b = NativeBridge(server, store, { "$server/sessions/1" })
        assertEquals("false", b.hasDeviceToken())
        b.storeDeviceToken("tok-1", "ccas2:abc.def")
        assertEquals("true", b.hasDeviceToken())
        assertEquals(DeviceToken("tok-1", "ccas2:abc.def"), runBlocking { store.get(server) })
    }

    @Test fun everyMethodNoOpsWhenThePageIsOffOrigin() {
        val store = TestTokenStores.create(tmp.newFile("o.preferences_pb").also { it.delete() })
        for (url in listOf("https://evil.example/", "about:blank", null)) {
            val b = NativeBridge(server, store, { url })
            assertEquals("", b.bridgeVersion())
            assertEquals("", b.capabilities())
            assertEquals("", b.hasDeviceToken())
            b.storeDeviceToken("tok-evil", "ccas2:evil")
        }
        assertNull(runBlocking { store.get(server) })
    }

    @Test fun storeRejectsMalformedTokens() {
        val store = TestTokenStores.create(tmp.newFile("m.preferences_pb").also { it.delete() })
        val b = NativeBridge(server, store, { server })
        b.storeDeviceToken("", "ccas2:x")
        b.storeDeviceToken("id", "")
        b.storeDeviceToken("id", "ccas2:x\r\nX-Evil: 1")
        b.storeDeviceToken("id\n2", "ccas2:x")
        b.storeDeviceToken("id", "ccas2:" + "a".repeat(5000))
        assertNull(runBlocking { store.get(server) })
    }
}
