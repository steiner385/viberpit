package com.viberpit.android.voice

import android.app.KeyguardManager
import android.content.Context

/** Whether the keyguard is showing. Read right before each decision, never cached. */
fun interface LockState {
    fun locked(): Boolean
}

/** No lock → false; swipe or PIN → true (measured on API 33/36). No keyguard service reads locked. */
class AndroidLockState(context: Context) : LockState {
    private val keyguard: KeyguardManager? = context.applicationContext.getSystemService(KeyguardManager::class.java)

    override fun locked(): Boolean = keyguard?.isKeyguardLocked ?: true
}
