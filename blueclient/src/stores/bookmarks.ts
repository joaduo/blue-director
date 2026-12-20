import { ref, watch } from 'vue'
import { defineStore } from 'pinia'
import { agent, ApiError, apiErrorText } from '../services/api'
import type { Bookmark } from '../services/api/bookmarks'
import { isDesktop } from '../composables/useViewport'
import { useAgentChatsStore } from './agentChats'
import { useChatStore } from './chat'
import { useConversationsStore } from './conversations'
import { useSecretaryFramesStore } from './secretaryFrames'
import { useSettingsStore } from './settings'
import { useUiStore } from './ui'

/** Saved message bubbles (docs/project-features/bluedirector.md):
 * the drawer's listing (`items`, fetched with the drawer's own
 * query/sort/scope params), the current conversation's event→bookmark
 * map driving bubble markers (`byEvent`), and the deep-link flow —
 * `jump` resolves the target server-side, switches conversation when
 * needed, pages the journal back until the event is loaded, then sets
 * `pendingAnchor` for AgentFrameList to scroll+flash. */
export const useBookmarksStore = defineStore('bookmarks', () => {
  const items = ref<Bookmark[]>([])
  const loading = ref(false)
  /** Row key (`u<eventId>`/`a<eventId>`) the stage scrolls to and
   * flashes — set by jump(), consumed by AgentFrameList. */
  const pendingAnchor = ref<string | null>(null)
  /** event_id → bookmark for the conversation on screen — the bubble
   * toggle state. Fetched scope-free of the drawer's own listing so
   * a scoped/searching drawer can't drop the markers. */
  const byEvent = ref(new Map<number, Bookmark>())
  /** Bumps on every `bookmarks_changed`/`conversation_deleted` bus
   * event — the drawer refetches its listing on it. */
  const version = ref(0)
  let listGeneration = 0
  let bubbleGeneration = 0

  const isBookmarked = (eventId: number | undefined) =>
    eventId != null && byEvent.value.has(eventId)

  /** The drawer's listing — params are the caller's (search text,
   * sort+order, scope ref). */
  async function refresh(
    opts: {
      q?: string
      sort?: 'date' | 'conversation' | 'text'
      order?: 'asc' | 'desc'
      ref?: string | null
    } = {}
  ) {
    const gen = ++listGeneration
    loading.value = true
    try {
      const res = await agent.listBookmarks(opts)
      if (gen === listGeneration) items.value = res.bookmarks
    } finally {
      if (gen === listGeneration) loading.value = false
    }
  }

  /** The bubble-marker map — bookmarks of `r` (default: the
   * conversation on screen). Marker icons are best-effort: a failed
   * fetch leaves the previous map. */
  async function refreshBubbles(r?: string | null) {
    const ref = r ?? useChatStore().conversationRef
    const gen = ++bubbleGeneration
    if (!ref) {
      byEvent.value = new Map()
      return
    }
    try {
      const res = await agent.listBookmarks({ ref })
      if (gen === bubbleGeneration) {
        byEvent.value = new Map(
          res.bookmarks.map((b) => [b.event_id, b])
        )
      }
    } catch {
      // Stale markers until the next refresh — never a toast for an
      // icon.
    }
  }

  /** The bus says bookmarks changed (any client's mutation) — or a
   * conversation vanished (dead flags recompute on the next read). */
  function notifyChanged() {
    version.value++
    void refreshBubbles()
  }

  // Conversation switches re-map the bubble markers.
  const chat = useChatStore()
  watch(
    () => chat.conversationRef,
    (r) => void refreshBubbles(r),
    { immediate: true }
  )

  /** Bubble toggle — add or remove the bookmark of one journal
   * event in the on-screen conversation. */
  async function toggle(eventId: number) {
    const ui = useUiStore()
    const hit = byEvent.value.get(eventId)
    if (hit) {
      const r = await ui.track(agent.deleteBookmark(hit.id), {
        pending: 'Removing bookmark…',
        ok: 'Bookmark removed',
        title: 'Bookmark',
        quiet: true,
      })
      if (r === undefined) return
      const next = new Map(byEvent.value)
      next.delete(eventId)
      byEvent.value = next
      items.value = items.value.filter((b) => b.id !== hit.id)
    } else {
      const ref = chat.conversationRef
      if (!ref) return
      const res = await ui.track(agent.createBookmark(ref, eventId), {
        pending: 'Bookmarking…',
        ok: 'Bookmarked',
        title: 'Bookmark',
        quiet: true,
      })
      if (res === undefined) return
      byEvent.value = new Map([
        ...byEvent.value,
        [eventId, res.bookmark],
      ])
    }
  }

  /** Drawer delete. */
  async function remove(b: Bookmark) {
    const ui = useUiStore()
    const r = await ui.track(agent.deleteBookmark(b.id), {
      pending: 'Removing bookmark…',
      ok: 'Bookmark removed',
      title: 'Bookmark',
      quiet: true,
    })
    if (r === undefined) return
    items.value = items.value.filter((x) => x.id !== b.id)
    const next = new Map(byEvent.value)
    next.delete(b.event_id)
    byEvent.value = next
  }

  /** Note edit (blank clears). */
  async function saveNote(b: Bookmark, note: string) {
    const res = await useUiStore().track(agent.patchBookmark(b.id, note), {
      pending: 'Saving note…',
      ok: 'Note saved',
      title: 'Bookmark note',
      quiet: true,
    })
    if (res === undefined) return
    b.note = res.bookmark.note
  }

  /** Deep-link a bookmark: resolve the jump target (the server keeps
   * it truthful — a 404 means it went dead since the listing), open
   * its conversation on the secretary stage, page the journal back
   * until the event is loaded, then point AgentFrameList at the row. */
  async function jump(b: Bookmark) {
    const ui = useUiStore()
    const convs = useConversationsStore()
    if (b.dead) {
      ui.toast(
        'The bookmarked message is gone — its conversation or the message itself was deleted',
        'error'
      )
      return
    }
    try {
      const t = await agent.bookmarkTarget(b.id)
      if (chat.conversationRef !== t.ref) {
        const r = await convs.resume(t.ref)
        if (!r) return
      }
      const settings = useSettingsStore()
      if (settings.agentChatStage) useAgentChatsStore().activateSecretary()
      const ok = await useSecretaryFramesStore().ensureEvent(
        t.event_id,
        t.ref
      )
      if (!ok) {
        ui.toast('The bookmarked message is gone', 'error')
        return
      }
      pendingAnchor.value = `${t.frame_kind === 'user_message' ? 'u' : 'a'}${t.event_id}`
      // A successful jump closes whichever bookmarks surface covers
      // the stage: below sm every drawer overlays it; on desktop the
      // floating panel auto-hides — a pinned docked column stays.
      if (!isDesktop()) {
        ui.drawer = null
        ui.bookmarksFloatOpen = false
      } else if (!settings.bookmarksPinned) {
        ui.bookmarksFloatOpen = false
      }
    } catch (e) {
      if (e instanceof ApiError && e.status === 404) {
        // Went dead between the listing and the click — mark it so the
        // row greys out without another fetch.
        b.dead = true
        ui.toast('The bookmarked message is gone', 'error')
      } else {
        ui.toast(`Jump failed: ${apiErrorText(e)}`, 'error')
      }
    }
  }

  return {
    items,
    loading,
    pendingAnchor,
    byEvent,
    version,
    isBookmarked,
    refresh,
    refreshBubbles,
    notifyChanged,
    toggle,
    remove,
    saveNote,
    jump,
  }
})
