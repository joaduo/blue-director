package com.bluesmart.lab.stt

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import com.bluesmart.lab.BuildConfig

/**
 * Background entry point for adb automation (declared in the debug manifest
 * only). Works with the screen locked for recordings; live mic sessions need
 * the activity in the foreground.
 *
 * ```
 * adb shell am broadcast -n com.bluesmart.lab/.stt.SttAutomationReceiver \
 *   -a com.bluesmart.lab.action.STT_RUN --es engine all --es file rec_x.wav --es runId r1
 * ```
 */
class SttAutomationReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        if (BuildConfig.DEBUG && SttAutomation.handles(intent)) SttAutomation.handle(context, intent)
    }
}
