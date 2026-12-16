package com.bluesmart.recorder.ui.theme

import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.darkColorScheme
import androidx.compose.material3.lightColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.Immutable
import androidx.compose.runtime.staticCompositionLocalOf
import androidx.compose.ui.graphics.Color

/** Recorder state colors (not part of the Material scheme). */
@Immutable
data class RecorderColors(
    val recording: Color,
    val connecting: Color,
    val idle: Color,
    val idleStroke: Color,
    val recordingLabel: Color,
    val connectingLabel: Color,
    val recordingBackground: Color,
    val connectingBackground: Color,
    /** SMS mode's accent — its drawer icon, pin buttons and panel header. */
    val smsAccent: Color,
)

private val LightRecorderColors = RecorderColors(
    recording = Color(0xFFE53935),
    connecting = Color(0xFFFFA000),
    idle = Color(0xFF9E9E9E),
    idleStroke = Color(0xFF616161),
    recordingLabel = Color(0xFFC62828),
    connectingLabel = Color(0xFFE65100),
    recordingBackground = Color(0xFFFFEBEE),
    connectingBackground = Color(0xFFFFF8E1),
    smsAccent = Color(0xFF00897B),
)

private val DarkRecorderColors = LightRecorderColors.copy(
    idle = Color(0xFF757575),
    idleStroke = Color(0xFFBDBDBD),
    recordingLabel = Color(0xFFEF9A9A),
    connectingLabel = Color(0xFFFFCC80),
    recordingBackground = Color(0xFF3B1C1C),
    connectingBackground = Color(0xFF3A2F14),
    smsAccent = Color(0xFF4DB6AC),
)

val LocalRecorderColors = staticCompositionLocalOf { LightRecorderColors }

@Composable
fun BlueSmartTheme(
    darkTheme: Boolean = isSystemInDarkTheme(),
    content: @Composable () -> Unit,
) {
    val recorderColors = if (darkTheme) DarkRecorderColors else LightRecorderColors
    MaterialTheme(
        colorScheme = if (darkTheme) darkColorScheme() else lightColorScheme(),
    ) {
        CompositionLocalProvider(
            LocalRecorderColors provides recorderColors,
            content = content,
        )
    }
}
