package com.viberpit.android.push

import android.content.Context
import androidx.datastore.core.DataStore
import androidx.datastore.preferences.core.PreferenceDataStoreFactory
import androidx.datastore.preferences.core.Preferences
import androidx.datastore.preferences.core.booleanPreferencesKey
import androidx.datastore.preferences.core.edit
import androidx.datastore.preferences.core.stringPreferencesKey
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.distinctUntilChanged
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.flow.map
import org.json.JSONException
import org.json.JSONObject
import java.io.File

/** One server's registration: the endpoint the server holds for this phone (if any) and its state. */
data class PushRecord(val endpoint: String?, val state: PushState)

/** Per-origin push registrations, persisted so a cold-started [PushService] and a server removal find them. */
class PushRecordStore private constructor(private val dataStore: DataStore<Preferences>) {
    suspend fun get(origin: String): PushRecord? = decode(dataStore.data.first()[keyFor(origin)])

    fun state(origin: String): Flow<PushState?> =
        dataStore.data.map { decode(it[keyFor(origin)])?.state }.distinctUntilChanged()

    suspend fun put(origin: String, record: PushRecord) = update(origin) { record }

    /**
     * Read-modify-write in one DataStore transaction, so concurrent writers (the push service's
     * callbacks and the activity's register) never overwrite each other's endpoint. [change]
     * returning null leaves the entry as it was.
     */
    suspend fun update(origin: String, change: (PushRecord?) -> PushRecord?) {
        dataStore.edit { prefs ->
            val next = change(decode(prefs[keyFor(origin)])) ?: return@edit
            val json = JSONObject().put("state", PushState.encode(next.state))
            next.endpoint?.let { json.put("endpoint", it) }
            prefs[keyFor(origin)] = json.toString()
        }
    }

    suspend fun clear(origin: String) {
        dataStore.edit { it.remove(keyFor(origin)) }
    }

    /** True exactly once per install: the first caller asks for POST_NOTIFICATIONS, nobody after. */
    suspend fun claimNotificationPrompt(): Boolean {
        var first = false
        dataStore.edit {
            first = it[PROMPTED] != true
            it[PROMPTED] = true
        }
        return first
    }

    companion object {
        private val PROMPTED = booleanPreferencesKey("notification_prompted")

        private fun keyFor(origin: String) = stringPreferencesKey("push:$origin")

        private fun decode(raw: String?): PushRecord? {
            if (raw.isNullOrEmpty()) return null
            return try {
                val o = JSONObject(raw)
                val state = PushState.decode(o.optString("state")) ?: return null
                PushRecord(if (o.has("endpoint")) o.getString("endpoint") else null, state)
            } catch (_: JSONException) {
                null
            }
        }

        @Volatile private var instance: PushRecordStore? = null

        /** Process-wide store; DataStore forbids two instances on one file. */
        fun get(context: Context): PushRecordStore = instance ?: synchronized(this) {
            instance ?: create(File(context.applicationContext.filesDir, "datastore/push.preferences_pb"))
                .also { instance = it }
        }

        /** One store per file; callers own uniqueness (tests use a fresh file each). */
        internal fun create(file: File): PushRecordStore = PushRecordStore(
            PreferenceDataStoreFactory.create(
                scope = CoroutineScope(Dispatchers.IO + SupervisorJob()),
                produceFile = { file },
            ),
        )
    }
}
