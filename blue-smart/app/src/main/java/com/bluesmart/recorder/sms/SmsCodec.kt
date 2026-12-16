package com.bluesmart.recorder.sms

/**
 * Translator between on-air payload bytes and cleartext — the phone end
 * of the codec seam (`payload_b64` on the app's wire). Today [IdentityCodec]
 * is the only one: UTF-8 cleartext both ways, matching `codec.type:
 * identity` server-side. Compression/crypto translators plug into this
 * interface later without touching the UI or the receiver path.
 */
interface SmsCodec {
    fun encode(clear: ByteArray): ByteArray
    fun decode(payload: ByteArray): ByteArray
}

object IdentityCodec : SmsCodec {
    override fun encode(clear: ByteArray): ByteArray = clear
    override fun decode(payload: ByteArray): ByteArray = payload
}
