package com.viberpit.android.auth

import java.io.File
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey

/** Stores backed by a software AES key: Robolectric and the plain JVM have no AndroidKeyStore. */
object TestTokenStores {
    fun softwareKey(): SecretKey = KeyGenerator.getInstance("AES").apply { init(256) }.generateKey()

    fun create(file: File): DeviceTokenStore {
        val key = softwareKey()
        return DeviceTokenStore.create(file, AesGcmTokenCipher { key })
    }
}
