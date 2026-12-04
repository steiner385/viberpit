package com.viberpit.android.auth

import android.content.Context
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import androidx.datastore.core.DataStore
import androidx.datastore.preferences.core.PreferenceDataStoreFactory
import androidx.datastore.preferences.core.Preferences
import androidx.datastore.preferences.core.edit
import androidx.datastore.preferences.core.stringPreferencesKey
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.flow.first
import org.json.JSONException
import org.json.JSONObject
import java.io.File
import java.security.GeneralSecurityException
import java.security.KeyStore
import java.security.ProviderException
import java.util.Base64
import javax.crypto.AEADBadTagException
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

/** A server-minted `ccas2:` device token. [toString] redacts the secret so it never reaches a log. */
data class DeviceToken(val id: String, val token: String) {
    override fun toString(): String = "DeviceToken(id=$id, token=<redacted>)"
}

/** Authenticated encryption for the stored token; `aad` binds a ciphertext to its origin. */
interface TokenCipher {
    fun encrypt(plain: ByteArray, aad: ByteArray): ByteArray

    /** Throws [GeneralSecurityException] when the blob was not sealed by this key for this `aad`. */
    fun decrypt(blob: ByteArray, aad: ByteArray): ByteArray
}

/** AES-256-GCM, blob = 12-byte IV || ciphertext+tag. The key source is injected (Keystore in the app). */
class AesGcmTokenCipher(private val key: () -> SecretKey) : TokenCipher {
    override fun encrypt(plain: ByteArray, aad: ByteArray): ByteArray {
        val cipher = Cipher.getInstance(TRANSFORMATION)
        // No caller IV: the provider draws a fresh random one (Keystore keys require that).
        cipher.init(Cipher.ENCRYPT_MODE, key())
        cipher.updateAAD(aad)
        val iv = cipher.iv
        check(iv.size == IV_BYTES) { "unexpected GCM IV length" }
        return iv + cipher.doFinal(plain)
    }

    override fun decrypt(blob: ByteArray, aad: ByteArray): ByteArray {
        if (blob.size <= IV_BYTES) throw AEADBadTagException("short blob")
        val cipher = Cipher.getInstance(TRANSFORMATION)
        cipher.init(Cipher.DECRYPT_MODE, key(), GCMParameterSpec(TAG_BITS, blob, 0, IV_BYTES))
        cipher.updateAAD(aad)
        return cipher.doFinal(blob, IV_BYTES, blob.size - IV_BYTES)
    }

    private companion object {
        const val TRANSFORMATION = "AES/GCM/NoPadding"
        const val IV_BYTES = 12
        const val TAG_BITS = 128
    }
}

/** The non-exportable AndroidKeyStore key that seals device tokens. */
object KeystoreTokenKey {
    private const val PROVIDER = "AndroidKeyStore"
    private const val ALIAS = "viberpit.device_token.v1"

    @Synchronized
    fun getOrCreate(): SecretKey {
        val ks = KeyStore.getInstance(PROVIDER).apply { load(null) }
        (ks.getKey(ALIAS, null) as? SecretKey)?.let { return it }
        val generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, PROVIDER)
        generator.init(
            KeyGenParameterSpec.Builder(ALIAS, KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT)
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setKeySize(256)
                .setRandomizedEncryptionRequired(true)
                // No user-auth / unlocked-device requirement: background work runs on a locked phone.
                .build(),
        )
        return generator.generateKey()
    }
}

/** What [DeviceTokenStore.lookup] found for an origin. */
sealed interface TokenLookup {
    data class Present(val token: DeviceToken) : TokenLookup

    data object Absent : TokenLookup

    /** An entry exists but the Keystore failed transiently; it is kept and may read fine next time. */
    data object Unavailable : TokenLookup
}

/**
 * Device tokens, one per server origin, sealed with [TokenCipher] and persisted in DataStore.
 * Never handed to the WebView: the bridge can only store and ask "is there one?".
 */
class DeviceTokenStore private constructor(
    internal val dataStore: DataStore<Preferences>,
    private val cipher: TokenCipher,
) {
    /**
     * What is stored for the origin. Only a provably dead entry is dropped (and reads as
     * [TokenLookup.Absent]) — wrong key/AAD (a lost or regenerated Keystore key fails the GCM tag) or
     * corrupt bytes. A transient Keystore error is [TokenLookup.Unavailable] and keeps the entry, so a
     * busy keystore never deletes a live token, nor looks like "no token" to a caller that would
     * re-mint one on the server.
     */
    suspend fun lookup(origin: String): TokenLookup {
        val key = stringPreferencesKey(keyFor(origin))
        val sealed = dataStore.data.first()[key] ?: return TokenLookup.Absent
        return when (val opened = open(origin, sealed)) {
            is Opened.Token -> TokenLookup.Present(opened.token)
            Opened.Dead -> {
                dataStore.edit { if (it[key] == sealed) it.remove(key) }
                TokenLookup.Absent
            }
            Opened.Unavailable -> TokenLookup.Unavailable
        }
    }

    /** The origin's token, or null when it is absent or (transiently) unreadable — see [lookup]. */
    suspend fun get(origin: String): DeviceToken? = (lookup(origin) as? TokenLookup.Present)?.token

    suspend fun put(origin: String, token: DeviceToken) {
        val plain = JSONObject().put("id", token.id).put("token", token.token).toString()
        val sealed = Base64.getEncoder().encodeToString(cipher.encrypt(plain.toByteArray(), origin.toByteArray()))
        dataStore.edit { it[stringPreferencesKey(keyFor(origin))] = sealed }
    }

    suspend fun clear(origin: String) {
        dataStore.edit { it.remove(stringPreferencesKey(keyFor(origin))) }
    }

    /**
     * Clears the origin's token only while it is still [token] (same id), in one transaction: a
     * 401 for an old token that lands after a sign-in stored a fresh one must not clear the fresh
     * one. An unreadable entry is kept — it cannot be shown to be [token].
     */
    suspend fun clearIfCurrent(origin: String, token: DeviceToken) {
        val key = stringPreferencesKey(keyFor(origin))
        dataStore.edit { prefs ->
            val sealed = prefs[key] ?: return@edit
            if ((open(origin, sealed) as? Opened.Token)?.token?.id == token.id) prefs.remove(key)
        }
    }

    private sealed interface Opened {
        data class Token(val token: DeviceToken) : Opened
        data object Dead : Opened
        data object Unavailable : Opened
    }

    private fun open(origin: String, sealed: String): Opened {
        val blob = try {
            Base64.getDecoder().decode(sealed)
        } catch (_: IllegalArgumentException) {
            return Opened.Dead
        }
        val plain = try {
            cipher.decrypt(blob, origin.toByteArray())
        } catch (_: AEADBadTagException) {
            return Opened.Dead
        } catch (_: GeneralSecurityException) {
            return Opened.Unavailable
        } catch (_: ProviderException) {
            return Opened.Unavailable
        }
        return try {
            val o = JSONObject(String(plain))
            Opened.Token(DeviceToken(o.getString("id"), o.getString("token")))
        } catch (_: JSONException) {
            Opened.Dead
        }
    }

    companion object {
        internal fun keyFor(origin: String) = "token:$origin"

        @Volatile private var instance: DeviceTokenStore? = null

        /** Process-wide store; DataStore forbids two instances on one file. */
        fun get(context: Context): DeviceTokenStore = instance ?: synchronized(this) {
            instance ?: create(
                File(context.applicationContext.filesDir, "datastore/device_tokens.preferences_pb"),
                AesGcmTokenCipher(KeystoreTokenKey::getOrCreate),
            ).also { instance = it }
        }

        /** One store per file; callers own uniqueness (tests use a fresh file and a software key). */
        internal fun create(file: File, cipher: TokenCipher): DeviceTokenStore = DeviceTokenStore(
            PreferenceDataStoreFactory.create(
                scope = CoroutineScope(Dispatchers.IO + SupervisorJob()),
                produceFile = { file },
            ),
            cipher,
        )
    }
}
