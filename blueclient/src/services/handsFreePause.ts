import { computed, ref } from 'vue'
import { storage, storageKeys } from './storage'

/** Persisted pause for the hands-free loop (the take store): a
 * page reload must not silently reopen the mic — the loop stays
 * braked until an explicit resume clears the flag. The stored value
 * is the pause cause ('manual' | 'auto-silence'); a missing or
 * unknown value means not paused, so incognito/private windows and
 * cleared storage fall back to the default (hands-free runs). */
export type HandsFreePauseCause = 'manual' | 'auto-silence'

const KEY = storageKeys.handsFreePause

function load(): HandsFreePauseCause | null {
  const raw = storage.get(KEY)
  return raw === 'manual' || raw === 'auto-silence' ? raw : null
}

/** Why the loop is paused; `null` = running. Mirrored to
 * localStorage on every change. */
export const handsFreePauseCause = ref<HandsFreePauseCause | null>(load())
export const handsFreePaused = computed(
  () => handsFreePauseCause.value != null
)

/** Brake the loop and persist the cause (the brake button's manual
 * pause, or the auto-pause after too many silent takes). */
export function pauseHandsFree(cause: HandsFreePauseCause) {
  handsFreePauseCause.value = cause
  storage.set(KEY, cause)
}

/** Resume path: every unpause clears the flag so it can't go stale
 * and permanently disable hands-free. */
export function resumeHandsFree() {
  handsFreePauseCause.value = null
  storage.remove(KEY)
}
