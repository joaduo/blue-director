package com.bluesmart.recorder.blue

import android.util.Base64
import java.security.MessageDigest

/**
 * Client credential scheme shared with Port Keeper and the web client:
 * the app stores and sends H1 = sha256("blue-secretary:1:" + user +
 * ":" + password) in place of the password — the server forwards it
 * to the keeper's /clients/verify and never sees the plaintext. Must
 * stay in sync with `port_keeper.clients.client_credential`.
 */
internal object ClientAuth {

    private const val CONTEXT = "blue-secretary:1"

    fun h1(user: String, password: String): String {
        val digest = MessageDigest.getInstance("SHA-256")
            .digest("$CONTEXT:$user:$password".toByteArray(Charsets.UTF_8))
        return digest.joinToString("") { "%02x".format(it) }
    }

    /** `Basic base64(user:credential)` — the credential is already H1. */
    fun basic(user: String, credential: String): String =
        "Basic " + Base64.encodeToString(
            "$user:$credential".toByteArray(Charsets.UTF_8),
            Base64.NO_WRAP,
        )
}
