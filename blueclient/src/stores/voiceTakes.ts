import { defineStore } from 'pinia'

export interface SentTake {
  /** Conversation the upload was pinned to (the requested
   * `?conversation`, else the ref the 202 reported back). */
  ref: string | null
  sentAt: number
  /** Who started the take (`?origin=` — informational). */
  origin: string
}

/** Takes uploaded with `forward=1`: the server minted their turn_id
 * and runs STT + dispatch itself, so anything it reports for them
 * later — closing `notice`s, drops, future per-take callbacks —
 * correlates back through this registry to the conversation the
 * upload was pinned to. Bounded: only recent takes matter. */
export const useVoiceTakesStore = defineStore('voiceTakes', () => {
  const MAX_TAKES = 64
  const takes = new Map<string, SentTake>()

  function track(turnId: string, entry: Omit<SentTake, 'sentAt'>) {
    takes.delete(turnId)
    takes.set(turnId, { ...entry, sentAt: Date.now() })
    while (takes.size > MAX_TAKES) {
      takes.delete(takes.keys().next().value!)
    }
  }

  function lookup(turnId: string): SentTake | undefined {
    return takes.get(turnId)
  }

  return { track, lookup }
})
