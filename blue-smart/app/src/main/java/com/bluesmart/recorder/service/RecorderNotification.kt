package com.bluesmart.recorder.service

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Intent
import android.content.pm.ServiceInfo
import android.annotation.SuppressLint
import android.graphics.BitmapFactory
import android.view.View
import android.widget.RemoteViews
import androidx.core.app.NotificationCompat
import androidx.core.app.ServiceCompat
import androidx.media3.common.MediaMetadata
import androidx.media3.session.MediaSession
import androidx.media3.session.MediaStyleNotificationHelper
import androidx.media3.common.util.UnstableApi
import com.bluesmart.recorder.MainActivity
import com.bluesmart.recorder.R
import com.bluesmart.recorder.blue.TakeOrigin
import com.bluesmart.recorder.log.EventLog

/**
 * The foreground-service notification: channel, MediaStyle card and the
 * Hands Free control panel shown while media buttons are off. Views the
 * service state through [Host] so the service itself stays out of it.
 */
@androidx.annotation.OptIn(UnstableApi::class)
internal class RecorderNotification(
    private val service: Service,
    private val host: Host,
) {
    interface Host {
        fun mediaButtonsArmed(): Boolean
        fun currentMetadata(): MediaMetadata
        fun mediaSession(): MediaSession?
        fun recordingArtwork(): ByteArray
        fun idleArtwork(): ByteArray
        fun handsFreePref(): Boolean
        fun hasMicPermission(): Boolean
    }

    /**
     * The lockscreen must show the notification with its buttons (the
     * panel while media buttons are off): the channel is PUBLIC, and
     * DEFAULT importance — LOW counts as "silent", which many devices hide
     * from the lockscreen — with no sound or vibration, so it still never
     * makes a noise.
     */
    fun createChannel() {
        val manager = service.getSystemService(NotificationManager::class.java)
        try {
            manager.deleteNotificationChannel(LEGACY_CHANNEL_ID) // created LOW, frozen
        } catch (e: SecurityException) {
            // A foreground notification still on it — retried on the next start.
            EventLog.debug(tag = EventLog.AUDIO, message = "legacy notification channel kept: ${e.message}")
        }
        manager.createNotificationChannel(
            NotificationChannel(
                CHANNEL_ID,
                service.getString(R.string.channel_name),
                NotificationManager.IMPORTANCE_DEFAULT
            ).apply {
                lockscreenVisibility = Notification.VISIBILITY_PUBLIC
                setSound(null, null)
                enableVibration(false)
                setShowBadge(false)
            }
        )
    }

    /**
     * Declares MICROPHONE type only when RECORD_AUDIO is granted. The service is
     * started from the visible activity, so the microphone type keeps mic access
     * once the screen is off.
     */
    // The FOREGROUND_SERVICE_TYPE_* ints are inlined at compile time — no API-29/30 symbol is linked.
    @SuppressLint("InlinedApi")
    private fun foregroundTypes(): Int {
        var type = ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK
        if (host.hasMicPermission()) {
            type = type or ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE
        }
        return type
    }

    fun startForegroundWithType() {
        ServiceCompat.startForeground(
            service, NOTIFICATION_ID, build(), foregroundTypes()
        )
    }

    fun update() {
        service.getSystemService(NotificationManager::class.java)
            .notify(NOTIFICATION_ID, build())
    }

    /**
     * MediaStyle notification bound to the session. On Android 13+ the system
     * media player renders title, artwork and buttons from the session itself;
     * the fields set here are the fallback for older versions.
     */
    private fun build(): Notification {
        if (ControlPanel.visible(ServiceStatus.current, host.mediaButtonsArmed())) return buildPanel()
        val recording = ServiceStatus.current.recording
        val metadata = host.currentMetadata()
        val artwork = if (recording) host.recordingArtwork() else host.idleArtwork()
        val builder = NotificationCompat.Builder(service, CHANNEL_ID)
            .setSmallIcon(if (recording) R.drawable.ic_record else R.drawable.ic_mic)
            .setContentTitle(metadata.title)
            .setContentText(metadata.artist)
            .setLargeIcon(BitmapFactory.decodeByteArray(artwork, 0, artwork.size))
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setVisibility(NotificationCompat.VISIBILITY_PUBLIC)
            .setContentIntent(pendingActivityIntent())
            // Fallback for systems that cancel the notification on a swipe
            // instead of (or besides) stopping the session.
            .setDeleteIntent(serviceIntent(8, RecordingMediaService.ACTION_MEDIA_BUTTONS_OFF))
            .apply {
                // Without the session there is no Record button — only a stop
                // for a take the app itself started.
                if (recording || host.mediaButtonsArmed()) {
                    addAction(
                        if (recording) R.drawable.ic_stop else R.drawable.ic_record,
                        if (recording) stopLabel() else "Record",
                        PendingIntent.getService(
                            service, 1,
                            Intent(service, RecordingMediaService::class.java)
                                .setAction(RecordingMediaService.ACTION_TOGGLE)
                                .putExtra(RecordingMediaService.EXTRA_ORIGIN, TakeOrigin.NOTIFICATION),
                            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
                        )
                    )
                }
                // A kept failed take offers its resend until one goes through.
                if (ServiceStatus.current.retryPending) {
                    addAction(R.drawable.ic_refresh, "Retry", serviceIntent(9, RecordingMediaService.ACTION_RETRY))
                }
            }
            .addAction(R.drawable.ic_close, "Exit", serviceIntent(2, RecordingMediaService.ACTION_STOP))
        if (recording) builder.setColor(0xFFE53935.toInt()).setColorized(false)
        host.mediaSession()?.let { session ->
            builder.setStyle(
                MediaStyleNotificationHelper.MediaStyle(session)
                    .setShowActionsInCompactView(0)
            )
        }
        return builder.build()
    }

    /**
     * Media buttons off and connected: the foreground notification becomes
     * the Hands Free bottom bar (see [ControlPanel]) — public, so every
     * button works from the lockscreen; they all target this service, so
     * nothing asks to unlock. Same handlers as the app's bar. Collapsed:
     * marquee, repeat, cancel/queue/record-resume, record/interrupt;
     * expanded adds the media-keys and hands-free toggles on a second row.
     */
    private fun buildPanel(): Notification {
        val state = ServiceStatus.current
        val metadata = host.currentMetadata()
        val collapsed = RemoteViews(service.packageName, R.layout.notification_panel)
        val expanded = RemoteViews(service.packageName, R.layout.notification_panel_expanded)
        listOf(collapsed, expanded).forEach { bindPanelRow(it, state, metadata.title) }
        bindPanelToggles(expanded, state)
        return NotificationCompat.Builder(service, CHANNEL_ID)
            .setSmallIcon(if (state.recording) R.drawable.ic_record else R.drawable.ic_mic)
            // Fallbacks for surfaces that skip custom views.
            .setContentTitle(metadata.title)
            .setContentText(metadata.artist)
            .setStyle(NotificationCompat.DecoratedCustomViewStyle())
            .setCustomContentView(collapsed)
            .setCustomBigContentView(expanded)
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setVisibility(NotificationCompat.VISIBILITY_PUBLIC)
            .setContentIntent(pendingActivityIntent())
            .build()
    }

    /** First row: marquee, repeat, the cancel/queue/record-resume slot and record/interrupt — icons follow the state. */
    private fun bindPanelRow(views: RemoteViews, state: RecorderState, status: CharSequence?) = views.apply {
        setTextViewText(R.id.panel_status, status)
        setOnClickPendingIntent(R.id.panel_repeat, serviceIntent(6, RecordingMediaService.ACTION_REPEAT))

        // A kept failed take offers its resend until one goes through.
        setViewVisibility(R.id.panel_retry, if (state.retryPending) View.VISIBLE else View.GONE)
        setOnClickPendingIntent(R.id.panel_retry, notificationIntent(9, RecordingMediaService.ACTION_RETRY))

        when (ControlPanel.slot(state)) {
            ControlPanel.Slot.NONE -> setViewVisibility(R.id.panel_slot, View.INVISIBLE)
            ControlPanel.Slot.CANCEL -> {
                setViewVisibility(R.id.panel_slot, View.VISIBLE)
                setImageViewResource(R.id.panel_slot, R.drawable.ic_close)
                setInt(R.id.panel_slot, "setColorFilter", service.getColor(R.color.panel_error))
                setContentDescription(
                    R.id.panel_slot,
                    "Cancel take - Discard the recording; nothing is transcribed or sent",
                )
                setOnClickPendingIntent(R.id.panel_slot, notificationIntent(3, RecordingMediaService.ACTION_CANCEL))
            }
            ControlPanel.Slot.QUEUE -> {
                setViewVisibility(R.id.panel_slot, View.VISIBLE)
                setImageViewResource(R.id.panel_slot, R.drawable.ic_queue)
                setInt(R.id.panel_slot, "setColorFilter", service.getColor(R.color.panel_active))
                setContentDescription(
                    R.id.panel_slot,
                    "Queue a take - Record now; the message sends when the current reply ends",
                )
                // A plain toggle: the take opens without cutting the reply.
                setOnClickPendingIntent(R.id.panel_slot, notificationIntent(7, RecordingMediaService.ACTION_TOGGLE))
            }
            ControlPanel.Slot.RECORD_RESUME -> {
                setViewVisibility(R.id.panel_slot, View.VISIBLE)
                setImageViewResource(R.id.panel_slot, R.drawable.ic_mic)
                setInt(R.id.panel_slot, "setColorFilter", service.getColor(R.color.panel_active))
                setContentDescription(
                    R.id.panel_slot,
                    "Record - The reply pauses and resumes after the take",
                )
                // The same plain take QUEUE uses: the take pauses the
                // speech by itself and the reply resumes when it ends.
                setOnClickPendingIntent(R.id.panel_slot, notificationIntent(7, RecordingMediaService.ACTION_TOGGLE))
            }
        }

        val (icon, tint, description) = when (ControlPanel.recordFace(state)) {
            ControlPanel.RecordFace.RECORD -> Triple(
                R.drawable.ic_record, null,
                "Record a take - Tap to start, tap again to send the audio",
            )
            ControlPanel.RecordFace.CONNECTING -> Triple(
                R.drawable.ic_stop, R.color.panel_paused,
                "Connecting headset mic - Tap to cancel",
            )
            ControlPanel.RecordFace.SEND -> Triple(
                R.drawable.ic_send, R.color.panel_error,
                "${stopLabel()} - End the take and send the audio",
            )
            ControlPanel.RecordFace.INTERRUPT_TURN -> Triple(
                R.drawable.ic_stop, R.color.panel_icon,
                "Interrupt and record - Stop the agent's reply and start a take right away",
            )
            ControlPanel.RecordFace.INTERRUPT_SPEECH -> Triple(
                R.drawable.ic_volume, R.color.panel_icon,
                "Interrupt and record - Stop the reading and start a take right away",
            )
        }
        setImageViewResource(R.id.panel_record, icon)
        tint?.let { setInt(R.id.panel_record, "setColorFilter", service.getColor(it)) }
        setContentDescription(R.id.panel_record, description)
        // The service re-checks "busy" at tap time: an idle tap during a reply interrupts it first.
        setOnClickPendingIntent(
            R.id.panel_record,
            notificationIntent(1, RecordingMediaService.ACTION_TOGGLE) {
                putExtra(RecordingMediaService.EXTRA_INTERRUPT, true)
            },
        )
    }

    /** Second row (expanded only): media keys back on, the hands-free loop and the global mute. */
    private fun bindPanelToggles(views: RemoteViews, state: RecorderState) = views.apply {
        val handsFree = host.handsFreePref()
        val paused = handsFree && state.handsFreePaused
        // Under mute the loop is suspended: the toggle reads on but takes no tap.
        val suspended = handsFree && state.muted
        setOnClickPendingIntent(R.id.panel_media_buttons, serviceIntent(5, RecordingMediaService.ACTION_MEDIA_BUTTONS_ON))
        setOnClickPendingIntent(R.id.panel_mute, serviceIntent(10, RecordingMediaService.ACTION_MUTE))
        if (!suspended) setOnClickPendingIntent(R.id.panel_hands_free, serviceIntent(4, RecordingMediaService.ACTION_HANDS_FREE))
        // Music mode ceded the keys to the player: the same button is then
        // the local way back to conversation (the service interrupts it).
        if (state.musicMode) {
            setInt(R.id.panel_media_buttons, "setColorFilter", service.getColor(R.color.panel_paused))
            setContentDescription(
                R.id.panel_media_buttons,
                "Media keys - Ceded to the music player (music mode); tap to return to conversation",
            )
        }
        // Blue whenever the loop is on — paused included (amber read
        // badly); amber for suspended so it reads "on hold".
        if (handsFree) {
            setInt(
                R.id.panel_hands_free, "setColorFilter",
                service.getColor(if (suspended) R.color.panel_paused else R.color.panel_active),
            )
        }
        setContentDescription(
            R.id.panel_hands_free,
            when {
                !handsFree -> "Hands-free conversation - Off; tap to reopen the mic after each reply"
                suspended -> "Hands-free conversation - Suspended while muted; unmute to resume it"
                paused -> "Hands-free conversation - Paused; any take resumes it"
                else -> "Hands-free conversation - On; the mic reopens after each reply is read"
            },
        )
        // The icon is the state, not the tap's action: a slashed
        // speaker while muted — the same pair the card slots use.
        setImageViewResource(R.id.panel_mute, if (state.muted) R.drawable.ic_volume_off else R.drawable.ic_volume)
        setInt(
            R.id.panel_mute, "setColorFilter",
            service.getColor(if (state.muted) R.color.panel_active else R.color.panel_icon),
        )
        setContentDescription(
            R.id.panel_mute,
            if (state.muted) "Mute - On: the app is silent; tap to unmute"
            else "Mute - Off; tap to silence the app",
        )
    }

    /** A service intent the notification sends as [TakeOrigin.NOTIFICATION]. */
    private fun notificationIntent(
        requestCode: Int,
        action: String,
        extras: Intent.() -> Unit = {},
    ): PendingIntent = PendingIntent.getService(
        service, requestCode,
        Intent(service, RecordingMediaService::class.java)
            .setAction(action)
            .putExtra(RecordingMediaService.EXTRA_ORIGIN, TakeOrigin.NOTIFICATION)
            .apply(extras),
        PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
    )

    private fun serviceIntent(requestCode: Int, action: String): PendingIntent =
        PendingIntent.getService(
            service, requestCode,
            Intent(service, RecordingMediaService::class.java).setAction(action),
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )

    fun pendingActivityIntent(): PendingIntent = PendingIntent.getActivity(
        service, 0,
        Intent(service, MainActivity::class.java),
        PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
    )

    /** What stopping a take does in the current mode. */
    private fun stopLabel() =
        if (ServiceStatus.current.mode == ServiceMode.BLUE) "Stop & send" else "Stop & save"

    companion object {
        private const val NOTIFICATION_ID = 1001
        private const val CHANNEL_ID = "recorder_v2"
        private const val LEGACY_CHANNEL_ID = "recorder"
    }
}
