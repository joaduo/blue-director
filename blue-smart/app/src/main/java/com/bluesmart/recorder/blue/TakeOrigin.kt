package com.bluesmart.recorder.blue

/** Kinds of sender that can start a take; each has a switch in blue Settings. */
enum class OriginClass(val label: String) {
    WATCH("Watch (Garmin Connect)"),
    PHONE("Phone (app, widget, notification)"),
    BLUETOOTH("Bluetooth buttons (headset, car)"),
    AUTO("Android Auto"),
    OTHER("Other apps"),
}

/**
 * Who sent a transport command: the controller's package as Media3 reports
 * it, or a pseudo-package for our own UI ("app", "notification").
 */
data class TakeOrigin(val packageName: String, val command: String, val atElapsed: Long) {

    val originClass: OriginClass get() = classify(packageName)

    /** Sent by System UI: the media card in the shade or on the lockscreen. */
    val fromSystemUi: Boolean get() = packageName == SYSTEM_UI

    override fun toString() = "$packageName ($command)"

    companion object {
        const val APP = "app"
        const val NOTIFICATION = "notification"
        const val UNKNOWN = "unknown"

        /** Pseudo-package of take ends the service itself decides (VAD, take limit). */
        const val VAD = "vad"
        const val LIMIT = "limit"

        /** System UI's package: the phone's media card (shade + lockscreen). */
        const val SYSTEM_UI = "com.android.systemui"

        private const val GARMIN = "com.garmin."
        private const val ANDROID_AUTO = "com.google.android.projection.gearhead"
        private val PHONE_PACKAGES = setOf(APP, NOTIFICATION, SYSTEM_UI, "com.bluesmart.recorder")
        private val BLUETOOTH_PACKAGES = setOf("com.android.bluetooth", "com.google.android.bluetooth")

        /**
         * Platform media-key paths that do not name the device: a wired or
         * Bluetooth button arrives as the legacy session or the media
         * button receiver. Counted as Bluetooth buttons.
         */
        private val KEY_EVENT_PACKAGES = setOf(
            "android.media.session.MediaController",
            "androidx.media3.session.legacy",
            "android",
        )

        /**
         * The real sender of a session command. With our media notification
         * controller connected, Media3 hands System UI's commands to the
         * callbacks as coming from that controller (our own package —
         * MediaSessionImpl.resolveControllerInfoForCallback); that controller
         * itself never sends any, so it stands for System UI.
         */
        fun senderPackage(packageName: String, isMediaNotificationController: Boolean): String =
            if (isMediaNotificationController) SYSTEM_UI else packageName

        fun classify(packageName: String): OriginClass = when {
            packageName.startsWith(GARMIN) -> OriginClass.WATCH
            packageName == ANDROID_AUTO -> OriginClass.AUTO
            packageName in PHONE_PACKAGES -> OriginClass.PHONE
            packageName in BLUETOOTH_PACKAGES || packageName in KEY_EVENT_PACKAGES -> OriginClass.BLUETOOTH
            else -> OriginClass.OTHER
        }
    }
}
