package com.viberpit.android.widget

import android.content.Context
import androidx.datastore.core.DataStore
import androidx.datastore.preferences.core.PreferenceDataStoreFactory
import androidx.datastore.preferences.core.Preferences
import androidx.datastore.preferences.core.edit
import androidx.datastore.preferences.core.stringPreferencesKey
import com.viberpit.android.server.ServerStore
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.combine
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.flow.map
import org.json.JSONException
import org.json.JSONObject
import java.io.File

/**
 * The widget's last [WidgetState], persisted in DataStore so the widget redraws without a fetch.
 * [state] is always about the active server: a state stored for another origin (the active server
 * was switched since) reads as [WidgetState.NoCounts], so another origin's counts are never shown.
 */
class WidgetStore private constructor(
    internal val dataStore: DataStore<Preferences>,
    private val activeOrigin: Flow<String?>,
) {
    private val stored: Flow<WidgetState> = dataStore.data.map { decode(it[STATE]) }

    val state: Flow<WidgetState> = combine(stored, activeOrigin) { s, active ->
        when {
            active == null -> WidgetState.NoServer
            WidgetState.originOf(s) == active -> s
            else -> WidgetState.NoCounts(active)
        }
    }

    /** The stored state as written, before the active-server filter. */
    suspend fun current(): WidgetState = stored.first()

    /**
     * Stores [state] through [WidgetState.settle] in one transaction (a failure keeps the same
     * origin's last counts, stale) and returns what is stored. A state for a server that is no
     * longer the active one (a refresh that began before a switch) is dropped, so it never
     * overwrites the new server's state; the stored state is returned unchanged.
     */
    suspend fun put(state: WidgetState): WidgetState {
        if (WidgetState.originOf(state) != activeOrigin.first()) return current()
        var settled: WidgetState = state
        dataStore.edit { prefs ->
            settled = WidgetState.settle(decode(prefs[STATE]), state)
            prefs[STATE] = encode(settled)
        }
        return settled
    }

    companion object {
        private val STATE = stringPreferencesKey("state")

        @Volatile private var instance: WidgetStore? = null

        /** Process-wide store; DataStore forbids two instances on one file. */
        fun get(context: Context): WidgetStore = instance ?: synchronized(this) {
            instance ?: create(
                File(context.applicationContext.filesDir, "datastore/widget.preferences_pb"),
                ServerStore.get(context).active.map { it?.origin },
            ).also { instance = it }
        }

        /** One store per file; callers own uniqueness (tests use a fresh file each). */
        internal fun create(file: File, activeOrigin: Flow<String?>): WidgetStore = WidgetStore(
            PreferenceDataStoreFactory.create(
                scope = CoroutineScope(Dispatchers.IO + SupervisorJob()),
                produceFile = { file },
            ),
            activeOrigin,
        )

        private fun encode(state: WidgetState): String {
            val o = JSONObject()
            when (state) {
                WidgetState.NoServer -> o.put("t", "none")
                is WidgetState.SignIn -> o.put("t", "signIn").put("origin", state.origin)
                is WidgetState.ServerTooOld -> o.put("t", "tooOld").put("origin", state.origin)
                is WidgetState.NoCounts -> o.put("t", "noCounts").put("origin", state.origin)
                is WidgetState.Counts -> o.put("t", "counts")
                    .put("origin", state.origin)
                    .put("host", state.host)
                    .put("needsYou", state.counts.needsYou)
                    .put("working", state.counts.working)
                    .put("waiting", state.counts.waiting)
                    .put("onlyNeedsYouSessionId", state.counts.onlyNeedsYouSessionId ?: JSONObject.NULL)
                    .put("fetchedAtMs", state.fetchedAtMs)
                    .put("stale", state.stale)
            }
            return o.toString()
        }

        /** Anything unreadable (corrupt, or from a later version) reads as [WidgetState.NoServer]; the flow never breaks. */
        private fun decode(raw: String?): WidgetState {
            if (raw.isNullOrEmpty()) return WidgetState.NoServer
            return try {
                val o = JSONObject(raw)
                val origin = o.optString("origin")
                when (o.optString("t")) {
                    "signIn" -> WidgetState.SignIn(origin.ifEmpty { return WidgetState.NoServer })
                    "tooOld" -> WidgetState.ServerTooOld(origin.ifEmpty { return WidgetState.NoServer })
                    "noCounts" -> WidgetState.NoCounts(origin.ifEmpty { return WidgetState.NoServer })
                    "counts" -> WidgetState.Counts(
                        origin = origin.ifEmpty { return WidgetState.NoServer },
                        host = o.getString("host"),
                        // The same tolerant reader as the server's reply.
                        counts = WidgetCounts.parse(raw) ?: return WidgetState.NoServer,
                        fetchedAtMs = o.getLong("fetchedAtMs"),
                        stale = o.getBoolean("stale"),
                    )
                    else -> WidgetState.NoServer
                }
            } catch (_: JSONException) {
                WidgetState.NoServer
            }
        }
    }
}
