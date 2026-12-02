package com.viberpit.android.web

import android.app.Activity
import android.net.Uri
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import androidx.activity.ComponentActivity
import androidx.activity.result.contract.ActivityResultContracts

/**
 * Bridges `<input type=file>` (attachments, camera capture) to the system picker.
 * Register in the Activity's init, before STARTED.
 */
class FileChooser(activity: ComponentActivity) {
    private var pending: ValueCallback<Array<Uri>>? = null

    private val launcher = activity.registerForActivityResult(ActivityResultContracts.StartActivityForResult()) { result ->
        val uris = if (result.resultCode == Activity.RESULT_OK) {
            WebChromeClient.FileChooserParams.parseResult(result.resultCode, result.data)
        } else {
            null
        }
        pending?.onReceiveValue(uris)
        pending = null
    }

    /** Returns true when the chooser was launched (the callback will be answered later). */
    fun show(callback: ValueCallback<Array<Uri>>, params: WebChromeClient.FileChooserParams): Boolean {
        pending?.onReceiveValue(null) // a new request supersedes an unanswered one
        pending = callback
        return try {
            launcher.launch(params.createIntent())
            true
        } catch (_: Exception) {
            pending = null
            callback.onReceiveValue(null)
            false
        }
    }
}
