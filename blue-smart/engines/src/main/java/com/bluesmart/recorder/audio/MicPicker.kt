package com.bluesmart.recorder.audio

import android.content.Context
import android.media.AudioDeviceInfo
import android.media.AudioManager
import com.bluesmart.recorder.log.EventLog

/**
 * Enumerates microphone input devices and persists the user's selection.
 * Selection is stored as (type, productName) and re-resolved on each recording
 * because device ids are not stable across reboots/reconnects.
 */
object MicPicker {

    const val TYPE_DEFAULT = -1
    private const val PREFS = "blue_smart_prefs"
    private const val KEY_MIC_TYPE = "mic_type"
    private const val KEY_MIC_NAME = "mic_name"
    private const val KEY_MIC_ADDRESS = "mic_address"
    private const val KEY_KEEP_CALL_MODE = "keep_call_mode"

    data class MicOption(val type: Int, val productName: String, val address: String = "") {
        val label: String
            get() = when {
                type == TYPE_DEFAULT -> "Default (system)"
                isBluetoothType(type) -> "${labelForType(type)} · $productName (call mode)"
                else -> "${labelForType(type)} · $productName"
            }
    }

    /** "Keep headset in call mode" experiment switch (see plan 4). */
    fun keepCallMode(context: Context): Boolean =
        prefs(context).getBoolean(KEY_KEEP_CALL_MODE, false)

    fun setKeepCallMode(context: Context, enabled: Boolean) {
        prefs(context).edit().putBoolean(KEY_KEEP_CALL_MODE, enabled).apply()
        EventLog.add(tag = EventLog.AUDIO, message = "keep headset in call mode: ${if (enabled) "ON" else "OFF"}")
    }

    fun listOptions(context: Context): List<MicOption> {
        val audioManager = context.getSystemService(AudioManager::class.java)
        val options = mutableListOf(MicOption(TYPE_DEFAULT, ""))
        audioManager.getDevices(AudioManager.GET_DEVICES_INPUTS).forEach { device ->
            options += MicOption(
                device.type,
                device.productName?.toString() ?: "unknown",
                if (android.os.Build.VERSION.SDK_INT >= 28) device.address else ""
            )
        }
        return options.distinctBy { it.type to it.productName }
    }

    /** Saves [option]; returns false (and does nothing) if it was already selected. */
    fun saveSelection(context: Context, option: MicOption): Boolean {
        val (type, name) = savedSelection(context)
        if (option.type == type && option.productName == name) return false
        prefs(context).edit()
            .putInt(KEY_MIC_TYPE, option.type)
            .putString(KEY_MIC_NAME, option.productName)
            .putString(KEY_MIC_ADDRESS, option.address)
            .apply()
        EventLog.add(tag = EventLog.AUDIO, message = "mic selected: ${option.label}")
        return true
    }

    /** Index of the persisted option inside [options], or 0 (default) if not found. */
    fun selectedIndex(context: Context, options: List<MicOption>): Int {
        val (type, name) = savedSelection(context)
        val index = options.indexOfFirst { it.type == type && it.productName == name }
        return if (index >= 0) index else 0
    }

    /**
     * Resolves the persisted selection to a live [AudioDeviceInfo].
     * Returns null for "Default" or when the saved device is unavailable (fallback + log).
     */
    fun resolveDevice(context: Context): AudioDeviceInfo? {
        val (type, name) = savedSelection(context)
        if (type == TYPE_DEFAULT) return null
        val audioManager = context.getSystemService(AudioManager::class.java)
        val device = audioManager.getDevices(AudioManager.GET_DEVICES_INPUTS).firstOrNull {
            it.type == type && (it.productName?.toString() ?: "") == name
        }
        if (device == null) {
            EventLog.error(tag = EventLog.AUDIO, message = "saved mic unavailable — falling back to default input")
        }
        return device
    }

    /** Bluetooth mics only work through the headset's call link. */
    fun isBluetoothMic(device: AudioDeviceInfo?): Boolean =
        device != null && isBluetoothType(device.type)

    /**
     * The persisted selection is a Bluetooth mic type. Unlike
     * [resolveDevice], this does not depend on the headset being present
     * right now — the call-link policy keys off it so a momentary absence
     * from the live device list is not read as "the user picked another mic".
     */
    fun savedIsBluetooth(context: Context): Boolean =
        isBluetoothType(savedSelection(context).first)

    private fun isBluetoothType(type: Int): Boolean =
        type == AudioDeviceInfo.TYPE_BLUETOOTH_SCO || type == AudioDeviceInfo.TYPE_BLE_HEADSET

    private fun savedSelection(context: Context): Pair<Int, String> {
        val p = prefs(context)
        return p.getInt(KEY_MIC_TYPE, TYPE_DEFAULT) to (p.getString(KEY_MIC_NAME, "") ?: "")
    }

    private fun prefs(context: Context) =
        context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)

    fun labelForType(type: Int): String = when (type) {
        AudioDeviceInfo.TYPE_BUILTIN_MIC -> "Built-in mic"
        AudioDeviceInfo.TYPE_BLUETOOTH_SCO -> "Bluetooth headset"
        AudioDeviceInfo.TYPE_BLE_HEADSET -> "BLE headset"
        AudioDeviceInfo.TYPE_WIRED_HEADSET -> "Wired headset"
        AudioDeviceInfo.TYPE_WIRED_HEADPHONES -> "Wired headphones"
        AudioDeviceInfo.TYPE_USB_DEVICE -> "USB audio"
        AudioDeviceInfo.TYPE_USB_HEADSET -> "USB headset"
        else -> "Input ($type)"
    }
}
