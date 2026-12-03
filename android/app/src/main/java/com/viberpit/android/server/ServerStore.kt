package com.viberpit.android.server

import android.content.Context
import androidx.datastore.core.DataStore
import androidx.datastore.preferences.core.PreferenceDataStoreFactory
import androidx.datastore.preferences.core.Preferences
import androidx.datastore.preferences.core.edit
import androidx.datastore.preferences.core.stringPreferencesKey
import com.viberpit.android.auth.DeviceTokenStore
import com.viberpit.android.push.PushRegistrar
import com.viberpit.android.widget.WidgetWork
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.flow.map
import org.json.JSONArray
import org.json.JSONException
import org.json.JSONObject
import java.io.File

data class SavedServer(val origin: String, val label: String)

/** Saved servers and the active one, persisted in a DataStore file. */
class ServerStore private constructor(
    internal val dataStore: DataStore<Preferences>,
    private val tokens: DeviceTokenStore,
    /** Unregisters the server's push; runs while its token still exists, so the DELETE can authenticate. */
    private val unregisterPush: suspend (String) -> Unit,
    /** The active server became this origin (every [setActive] caller gets it): the widget refreshes. */
    private val onActiveChanged: suspend (String) -> Unit,
) {
    val servers: Flow<List<SavedServer>> = dataStore.data.map { decode(it[SERVERS]) }

    val active: Flow<SavedServer?> = dataStore.data.map { prefs ->
        val origin = prefs[ACTIVE]
        decode(prefs[SERVERS]).firstOrNull { it.origin == origin }
    }

    suspend fun add(origin: String, label: String) {
        dataStore.edit { prefs ->
            val list = decode(prefs[SERVERS])
            val updated = if (list.any { it.origin == origin }) {
                list.map { if (it.origin == origin) SavedServer(origin, label) else it }
            } else {
                list + SavedServer(origin, label)
            }
            prefs[SERVERS] = encode(updated)
        }
    }

    /**
     * Forgets the server, its push registration and its device token (revoke the token
     * server-side from Settings › Devices). Push is unregistered before the token is cleared: its
     * DELETE needs the token. Best effort — an unreachable server never keeps a removed one.
     */
    suspend fun remove(origin: String) {
        dataStore.edit { prefs ->
            prefs[SERVERS] = encode(decode(prefs[SERVERS]).filterNot { it.origin == origin })
            if (prefs[ACTIVE] == origin) prefs.remove(ACTIVE)
        }
        try {
            unregisterPush(origin)
        } catch (e: CancellationException) {
            throw e
        } catch (_: Exception) {
            // Swallowed: the token below is cleared regardless.
        }
        tokens.clear(origin)
    }

    suspend fun isSaved(origin: String): Boolean = servers.first().any { it.origin == origin }

    /** Ignored when [origin] is not a saved server. */
    suspend fun setActive(origin: String) {
        var changed = false
        dataStore.edit { prefs ->
            if (decode(prefs[SERVERS]).any { it.origin == origin } && prefs[ACTIVE] != origin) {
                prefs[ACTIVE] = origin
                changed = true
            }
        }
        if (changed) onActiveChanged(origin)
    }

    suspend fun clearActive() {
        dataStore.edit { it.remove(ACTIVE) }
    }

    companion object {
        private val SERVERS = stringPreferencesKey("servers")
        private val ACTIVE = stringPreferencesKey("active_origin")

        @Volatile private var instance: ServerStore? = null

        /** Process-wide store; DataStore forbids two instances on one file. */
        fun get(context: Context): ServerStore = instance ?: synchronized(this) {
            instance ?: create(
                File(context.applicationContext.filesDir, "datastore/servers.preferences_pb"),
                DeviceTokenStore.get(context),
                PushRegistrar.forContext(context)::unregister,
                onActiveChanged = { WidgetWork.refreshSoon(context.applicationContext) },
            ).also { instance = it }
        }

        /** One store per file; callers own uniqueness (tests use a fresh file each). */
        internal fun create(
            file: File,
            tokens: DeviceTokenStore,
            unregisterPush: suspend (String) -> Unit = {},
            onActiveChanged: suspend (String) -> Unit = {},
        ): ServerStore = ServerStore(
            PreferenceDataStoreFactory.create(
                scope = CoroutineScope(Dispatchers.IO + SupervisorJob()),
                produceFile = { file },
            ),
            tokens,
            unregisterPush,
            onActiveChanged,
        )

        private fun encode(list: List<SavedServer>): String = JSONArray(
            list.map { JSONObject().put("origin", it.origin).put("label", it.label) },
        ).toString()

        private fun decode(raw: String?): List<SavedServer> {
            if (raw.isNullOrEmpty()) return emptyList()
            // Corrupt stored JSON must not break the Flow; treat it as no saved servers.
            return try {
                val array = JSONArray(raw)
                (0 until array.length()).map {
                    val o = array.getJSONObject(it)
                    SavedServer(o.getString("origin"), o.getString("label"))
                }
            } catch (_: JSONException) {
                emptyList()
            }
        }
    }
}
