package com.bluesmart.recorder.blue

import com.bluesmart.recorder.service.MediaAction
import com.bluesmart.recorder.service.MediaSlot

/**
 * Capture media keys (watch, headset, widget) through the silent-loop
 * session. Off releases the session so other apps can have the keys;
 * the service keeps running — replies and the chat are unaffected and
 * record taps from the app or the notification still work.
 */
var BluePrefs.mediaButtons: Boolean
    get() = prefs.getBoolean(BluePrefs.KEY_MEDIA_BUTTONS, true)
    set(value) = prefs.edit().putBoolean(BluePrefs.KEY_MEDIA_BUTTONS, value).apply()

/**
 * Which chat view a media key drives: [MediaKeysRoute.AUTO] follows
 * [lastView]; the other values pin the route manually. The armed flag
 * stays global either way — one headset, one session; only the
 * routing is contextual.
 */
var BluePrefs.mediaKeysRoute: MediaKeysRoute
    get() = prefs.getString(BluePrefs.KEY_MEDIA_KEYS_ROUTE, null)
        ?.let { name -> MediaKeysRoute.entries.firstOrNull { it.name == name } }
        ?: MediaKeysRoute.AUTO
    set(value) = prefs.edit().putString(BluePrefs.KEY_MEDIA_KEYS_ROUTE, value.name).apply()

/**
 * The chat view last opened — the app's start destination and the
 * view [MediaKeysRoute.AUTO] resolves to. Each chat screen writes it
 * when it composes; a fresh install reads [ChatView.BLUE].
 */
var BluePrefs.lastView: ChatView
    get() = prefs.getString(BluePrefs.KEY_LAST_VIEW, null)
        ?.let { name -> ChatView.entries.firstOrNull { it.name == name } }
        ?: ChatView.BLUE
    set(value) = prefs.edit().putString(BluePrefs.KEY_LAST_VIEW, value.name).apply()

/**
 * The action [slot] runs; a missing or unknown stored name falls back
 * to the slot's default, so a remap written by a newer build never
 * breaks an older one.
 */
fun BluePrefs.mediaAction(slot: MediaSlot): MediaAction =
    MediaSlot.resolve(slot, prefs.getString(BluePrefs.KEY_MEDIA_MAP + slot.key, null))

fun BluePrefs.setMediaAction(slot: MediaSlot, action: MediaAction) {
    prefs.edit().putString(BluePrefs.KEY_MEDIA_MAP + slot.key, action.name).apply()
}

/** Every slot's resolved action — the mapping table the Takes section edits. */
fun BluePrefs.mediaMap(): Map<MediaSlot, MediaAction> =
    MediaSlot.entries.associateWith(::mediaAction)

/** Quick toggles the Blue screen's bottom row shows; empty = the record button alone. */
var BluePrefs.bottomButtons: Set<BottomBarButton>
    get() = BluePrefs.parseBottomButtons(prefs.getStringSet(BluePrefs.KEY_BOTTOM_BUTTONS, null))
    set(value) = prefs.edit().putStringSet(BluePrefs.KEY_BOTTOM_BUTTONS, value.map { it.name }.toSet()).apply()

/** Whether [section] mirrors into [panel]'s quick settings. */
fun BluePrefs.quickShown(section: QuickSection, panel: QuickPanel): Boolean =
    prefs.getBoolean(section.pinKey(panel), section.quickDefault)

fun BluePrefs.setQuickShown(section: QuickSection, panel: QuickPanel, shown: Boolean) {
    prefs.edit().putBoolean(section.pinKey(panel), shown).apply()
}

/** The sections [panel]'s quick settings shows; empty hides its gear button. */
fun BluePrefs.quickSections(panel: QuickPanel): Set<QuickSection> =
    QuickSection.entries.filter { quickShown(it, panel) }.toSet()
