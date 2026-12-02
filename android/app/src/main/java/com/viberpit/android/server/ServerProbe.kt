package com.viberpit.android.server

import okhttp3.OkHttpClient
import okhttp3.Request
import org.json.JSONObject
import java.io.IOException
import java.util.concurrent.TimeUnit

/** Checks that an origin is a ViberPit server by reading `GET /api/config`. Blocking. */
object ServerProbe {
    sealed interface ProbeResult {
        /** A ViberPit server. [apiLevel] is null when the server predates `nativeApp`. */
        data class Ok(val apiLevel: Int?, val deviceTokens: Boolean) : ProbeResult

        /** 401/403 or a redirect: still saveable, sign-in happens in the WebView. */
        data object NeedsSignIn : ProbeResult

        data object NotViberPit : ProbeResult

        data class Unreachable(val message: String) : ProbeResult
    }

    private val client: OkHttpClient = OkHttpClient.Builder()
        .connectTimeout(10, TimeUnit.SECONDS)
        .readTimeout(10, TimeUnit.SECONDS)
        .writeTimeout(10, TimeUnit.SECONDS)
        .callTimeout(10, TimeUnit.SECONDS)
        .followRedirects(false)
        .followSslRedirects(false)
        .build()

    fun probe(origin: String): ProbeResult {
        val request = try {
            Request.Builder().url("$origin/api/config").header("Accept", "application/json").build()
        } catch (e: IllegalArgumentException) {
            return ProbeResult.Unreachable(e.message ?: "Invalid address")
        }
        return try {
            client.newCall(request).execute().use { response ->
                when {
                    response.code == 401 || response.code == 403 || response.isRedirect ->
                        ProbeResult.NeedsSignIn
                    response.code >= 500 -> ProbeResult.Unreachable("Server error (HTTP ${response.code})")
                    !response.isSuccessful -> ProbeResult.NotViberPit
                    else -> parse(response.body?.string().orEmpty())
                }
            }
        } catch (e: IOException) {
            ProbeResult.Unreachable(e.message ?: e.javaClass.simpleName)
        }
    }

    private fun parse(body: String): ProbeResult {
        val json = try {
            JSONObject(body)
        } catch (_: Exception) {
            return ProbeResult.NotViberPit
        }
        if (!json.has("engines")) return ProbeResult.NotViberPit
        val native = json.optJSONObject("nativeApp")
        return ProbeResult.Ok(
            apiLevel = native?.takeIf { it.has("apiLevel") }?.optInt("apiLevel"),
            deviceTokens = native?.optBoolean("deviceTokens", false) ?: false,
        )
    }
}
