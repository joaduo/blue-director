import { defineStore } from 'pinia'
import { reactive, watch } from 'vue'
import { storage, storageKeys } from '../services/storage'

const KEY = storageKeys.drafts
const CARETS_KEY = storageKeys.draftCarets

function load(): Record<string, string> {
  const parsed = storage.getJson<Record<string, unknown>>(KEY)
  if (parsed && typeof parsed === 'object') {
    return Object.fromEntries(
      Object.entries(parsed).filter(
        ([, v]) => typeof v === 'string' && v
      )
    ) as Record<string, string>
  }
  return {}
}

function loadCarets(): Record<string, number> {
  const parsed = storage.getJson<Record<string, unknown>>(CARETS_KEY)
  if (parsed && typeof parsed === 'object') {
    return Object.fromEntries(
      Object.entries(parsed).filter(
        ([, v]) => typeof v === 'number' && Number.isFinite(v)
      )
    ) as Record<string, number>
  }
  return {}
}

/** Composer drafts keyed per chat — `sec:<conversation ref>` for the
 * secretary, `agent:<blue_id>` for agent chats. Persisted to
 * localStorage so a half-typed message survives switching chats and
 * browser restarts. Empty drafts are dropped. */
export const useDraftsStore = defineStore('drafts', () => {
  const drafts = reactive<Record<string, string>>(load())
  /** Caret offset per draft key — the virtual cursor: dictation that
   * lands while its conversation is off screen inserts where the
   * caret was, and switching back restores the position. */
  const carets = reactive<Record<string, number>>(loadCarets())

  // A refused write (quota/private mode) keeps drafts memory-only.
  watch(drafts, () => storage.setJson(KEY, drafts))
  watch(carets, () => storage.setJson(CARETS_KEY, carets))

  function get(key: string | null): string {
    return key ? drafts[key] ?? '' : ''
  }

  function set(key: string | null, text: string) {
    if (!key) return
    if (text) drafts[key] = text
    else delete drafts[key]
  }

  /** Last known caret offset for a draft — clamped to its current
   * length by callers (edits may have shrunk the text since). */
  function getCaret(key: string | null): number | null {
    return key ? carets[key] ?? null : null
  }

  function setCaret(key: string | null, pos: number) {
    if (!key) return
    carets[key] = Math.max(0, Math.floor(pos))
  }

  return { drafts, carets, get, set, getCaret, setCaret }
})

export const secretaryDraftKey = (ref: string | null | undefined) =>
  `sec:${ref ?? 'none'}`
export const agentDraftKey = (blueId: string) => `agent:${blueId}`
