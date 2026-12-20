import { AGENT, del, get, patch, post } from './http'

/** A saved message bubble — `GET/POST /bookmarks` (docs:
 * docs/project-features/bluedirector.md). Anchors on the stored
 * journal event (`event_id` + `frame_kind`); `dead` marks a source
 * conversation or message that no longer exists. */
export interface Bookmark {
  id: string
  ref: string
  event_id: number
  frame_kind: 'user_message' | 'message' | string
  role: 'user' | 'agent' | string
  /** Bubble text snapshot (the search corpus — capped server-side). */
  text: string
  /** The prompting user message (agent replies only). */
  context: string | null
  /** Conversation title at creation time. */
  title: string | null
  created_at: string
  note: string | null
  /** Display snippet — head of text, or centered on a `q` match. */
  snippet: string | null
  dead: boolean
}

export const listBookmarks = (
  opts: {
    q?: string
    sort?: 'date' | 'conversation' | 'text'
    order?: 'asc' | 'desc'
    ref?: string | null
  } = {}
) => {
  const p = new URLSearchParams()
  if (opts.q) p.set('q', opts.q)
  if (opts.sort) p.set('sort', opts.sort)
  if (opts.order) p.set('order', opts.order)
  if (opts.ref) p.set('ref', opts.ref)
  const qs = p.toString()
  return get<{ bookmarks: Bookmark[] }>(
    AGENT,
    `/bookmarks${qs ? `?${qs}` : ''}`
  )
}

/** Save a bubble — idempotent per (ref, event_id): re-bookmarking
 * returns the existing entry (`created: false`). */
export const createBookmark = (ref: string, eventId: number) =>
  post<{ bookmark: Bookmark; created: boolean }>(AGENT, '/bookmarks', {
    ref,
    event_id: eventId,
  })

export const patchBookmark = (id: string, note: string | null) =>
  patch<{ bookmark: Bookmark }>(AGENT, `/bookmarks/${id}`, { note })

export const deleteBookmark = (id: string) =>
  del<{ deleted: string }>(AGENT, `/bookmarks/${id}`)

/** Jump-target resolution — 404 `dead_bookmark` detail when the
 * source is gone. */
export const bookmarkTarget = (id: string) =>
  get<{
    ref: string
    event_id: number
    frame_kind: string
    role: string
  }>(AGENT, `/bookmarks/${id}/target`)
