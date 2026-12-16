package com.bluesmart.recorder.service

/**
 * The remappable media controls. Each slot names a physical control — by
 * position, never by the action it currently holds — and carries a
 * persisted [MediaAction] (BluePrefs `blue_media_map_<key>`).
 *
 * The three transport keys are standard System UI controls: no custom
 * icon, they keep their platform glyphs whatever the mapped action. The
 * two lockscreen slots are the persistent custom buttons rendered by
 * `mediaButtons()` on the media card — their icon and name follow the
 * mapped action, and a `none` slot emits no button at all.
 *
 * Transport stop stays out of the table: System UI uses it for card
 * dismissal.
 */
enum class MediaSlot(
    /** Suffix of the `blue_media_map_` pref key — also the log token. */
    val key: String,
    /** Dropdown row label in the Takes settings section. */
    val label: String,
    /** The action a fresh install (or an unreadable stored value) runs. */
    val default: MediaAction,
) {
    /** The watch/headset toggle and the card's transport button. */
    PLAY_PAUSE("play_pause", "Play/pause", MediaAction.TOGGLE_RECORDING),
    PREVIOUS("previous", "Previous", MediaAction.REPLAY_LAST_RESPONSE),
    NEXT("next", "Next", MediaAction.CANCEL_OR_QUEUE),

    /** First persistent custom-button slot on the media card. */
    LOCKSCREEN_LEFT("lockscreen_left", "Lockscreen left", MediaAction.TOGGLE_RECORDING),

    /** Second persistent custom-button slot on the media card. */
    LOCKSCREEN_RIGHT("lockscreen_right", "Lockscreen right", MediaAction.DISMISS_MEDIA_BUTTONS),
    ;

    /** The slots rendered as custom buttons on the media card, in order. */
    val isCardButton: Boolean get() = this == LOCKSCREEN_LEFT || this == LOCKSCREEN_RIGHT

    companion object {
        /**
         * Resolves a stored action name to a [MediaAction]: null or
         * unknown — e.g. a retired action — falls back to the slot's
         * default, so a mapping written by a newer build never breaks
         * an older one.
         */
        fun resolve(slot: MediaSlot, storedName: String?): MediaAction =
            MediaAction.entries.firstOrNull { it.name == storedName } ?: slot.default
    }
}
