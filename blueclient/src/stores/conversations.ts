import { defineStore } from 'pinia'
import { computed, reactive, ref } from 'vue'
import { agent } from '../services/api'
import { busSend } from '../services/ws'
import { useLiveStore } from './live'
import { useSettingsStore } from './settings'
import { useUiStore } from './ui'
import type { ConvEntry, ConversationChoice, QueuedPrompt } from '../types'

/** Op-result key for a conversation row's status line (`ui.op`). */
export function convOpKey(ref: string): string {
  return `conv:${ref}`
}

export interface CurrentConv {
  ref: string
  title: string | null
  day?: string
}

function dayOf(ref: string) {
  return ref.split('#')[0]
}

/** This tab's pinned conversation (docs/reference/event-bus.md §11). Session
 * scope on purpose: two windows side by side must not share it, so it
 * never goes into the shared localStorage settings. */
const FOCUS_KEY = 'blueclient.conversationFocus'

function loadFocus(): string | null {
  try {
    return sessionStorage.getItem(FOCUS_KEY) || null
  } catch {
    return null
  }
}

function saveFocus(r: string | null) {
  try {
    if (r) sessionStorage.setItem(FOCUS_KEY, r)
    else sessionStorage.removeItem(FOCUS_KEY)
  } catch {
    // Storage blocked — the pin lasts for this page load only.
  }
}

export const useConversationsStore = defineStore('conversations', () => {
  const items = ref<ConvEntry[]>([])
  const activeRef = ref<string | null>(null)
  /** Which list the drawer is showing — `archived` swaps it for the
   * archived-conversations view (same component, other filter). */
  const view = ref<'active' | 'archived'>('active')
  /** The conversation shown in THIS client (may live outside the
   * listed day). Coupled it is the server-current one; decoupled it
   * is the pinned one. `activeRef` mirrors its ref. */
  const current = ref<CurrentConv | null>(null)
  /** The server-current conversation (hello_ack, conversation_changed,
   * the listing's `current_ref`) — what coupled clients, the voice
   * server and ref-less callers use. */
  const serverCurrentRef = ref<string | null>(null)
  /** This tab's pinned focus: null = coupled (follow server current),
   * a ref = decoupled (stay on it whatever the server switches to). */
  const pinnedRef = ref<string | null>(loadFocus())
  const decoupled = computed(() => pinnedRef.value != null)
  /** Day dir the list is showing. */
  const day = ref<string | null>(null)
  const loading = ref(false)
  /** Prompts waiting per conversation (server queues) — kept from the
   * snapshot and live `turn_queued`, dropped when their turn starts. */
  const queued = reactive(new Map<string, QueuedPrompt[]>())
  /** Open turns → the conversation each is bound to (any ref, the
   * current one included): drives the per-row busy dot and tells
   * background-turn events apart from a missed switch. */
  const turnRefs = reactive(new Map<string, string>())
  const ui = useUiStore()
  const settings = useSettingsStore()
  let currentGeneration = 0
  let serverGeneration = 0
  let refreshGeneration = 0
  let loadGeneration = 0
  /** Refs deleted/archived locally — the row is held in the list for a
   * beat so the green result stays readable, then the next refresh
   * drops it for real (the deferred row exit). */
  const leaving = new Set<string>()

  function setCurrent(ref: string, title: string | null) {
    currentGeneration++
    // Only a switch stamps "opened" — refreshes re-asserting the same
    // current ref don't move its position in that sort.
    if (ref !== activeRef.value) settings.markOpened(ref)
    activeRef.value = ref
    current.value = { ref, title, day: dayOf(ref) }
  }

  /** The server switched (or re-asserted) its current conversation.
   * Moves the shown one only while coupled. */
  function setServerCurrent(ref: string, title: string | null) {
    serverGeneration++
    serverCurrentRef.value = ref
    if (!decoupled.value) setCurrent(ref, title)
  }

  /** Pin this tab to `r` (null = couple again) and tell the server —
   * the socket is ordered, so a prompt sent afterwards lands after
   * it. While the socket is down the next `hello` carries it.
   * `current` (couple only) is what the tab shows as it couples — the
   * server's leader rule may move the global conversation there
   * (docs/reference/event-bus.md §11). */
  function setPinned(r: string | null, current: string | null = null) {
    pinnedRef.value = r
    saveFocus(r)
    busSend(
      r == null && current
        ? { type: 'focus', conversation: null, current }
        : { type: 'focus', conversation: r }
    )
  }

  async function refresh() {
    const generation = ++refreshGeneration
    const version = currentGeneration
    const serverVersion = serverGeneration
    loading.value = true
    try {
      // MRU across all days — the drawer isn't day-bounded; the
      // archived view asks the server for archived rows only.
      const res = await agent.conversations(
        true,
        view.value === 'archived' ? 'only' : undefined
      )
      if (generation !== refreshGeneration) return
      const fresh = res.conversations ?? []
      if (leaving.size) {
        const freshRefs = new Set(fresh.map((e) => e.ref))
        items.value = [
          ...items.value.filter(
            (e) => leaving.has(e.ref) && !freshRefs.has(e.ref)
          ),
          ...fresh,
        ]
      } else {
        items.value = fresh
      }
      day.value = res.day ?? null
      if (res.current_ref && serverVersion === serverGeneration) {
        serverCurrentRef.value = res.current_ref
      }
      if (decoupled.value) {
        // The shown conversation is ours — only its title follows.
        const cur = current.value
        const hit = cur && items.value.find((e) => e.ref === cur.ref)
        if (cur && hit && hit.title) cur.title = hit.title
      } else if (res.current_ref && version === currentGeneration) {
        const hit = items.value.find(
          (e) => e.ref === res.current_ref
        )
        setCurrent(res.current_ref, hit?.title ?? current.value?.title ?? null)
      }
    } finally {
      if (generation === refreshGeneration) loading.value = false
    }
  }

  /** New conversation. Coupled: created AND made server-current (every
   * coupled client moves). Decoupled: created without activation, then
   * pinned here only — nobody else moves. `projects` files it under
   * them from the start ("new conversation here" on a group). */
  async function create(choice?: ConversationChoice, projects?: string[]) {
    return ui.track(
      (async () => {
        if (decoupled.value) {
          const res = await agent.newConversation(undefined, choice, false, projects)
          await useLiveStore().focusOn(res.ref, res.title ?? null)
          await refresh()
          return res
        }
        const res = await agent.newConversation(undefined, choice, true, projects)
        setServerCurrent(res.ref, res.title)
        await refresh()
        return res
      })(),
      {
        pending: 'New conversation…',
        ok: (r) => `New conversation “${r.title || 'untitled'}”`,
        title: 'New conversation',
        quiet: true,
      }
    )
  }

  /** Show `ref`. Coupled: the global resume (switches server current —
   * every coupled client follows). Decoupled: a local pin only. */
  async function resume(ref: string) {
    const name = titleOf(ref)
    return ui.track(
      (async () => {
        if (decoupled.value) {
          await useLiveStore().focusOn(ref)
          return { ref, title: titleOf(ref) }
        }
        const res = await agent.resume(ref)
        setServerCurrent(res.ref, res.title)
        await refresh()
        return res
      })(),
      {
        pending: `Resuming ${name}…`,
        ok: `Resumed ${name}`,
        title: 'Resume conversation',
        key: convOpKey(ref),
        quiet: true,
      }
    )
  }

  /** A title changed (live `conversation_titled` or our own rename):
   * patch the row and the current header in place — no refresh wait. */
  function applyTitle(r: string, title: string | null) {
    const hit = items.value.find((e) => e.ref === r)
    if (hit) hit.title = title
    if (current.value?.ref === r) current.value.title = title
  }

  async function rename(ref: string, title: string) {
    const res = await ui.track(agent.rename(ref, title), {
      pending: `Renaming ${titleOf(ref)}…`,
      ok: `Renamed to “${title}”`,
      title: 'Rename conversation',
      key: convOpKey(ref),
      quiet: true,
    })
    if (!res) return false
    applyTitle(res.ref ?? ref, title)
    await refresh()
    return true
  }

  /** Switch the drawer between the active and the archived list. */
  async function setView(v: 'active' | 'archived') {
    if (v === view.value) return
    view.value = v
    await refresh()
  }

  /** An archive flag changed (live `conversation_archived` or our own
   * call): patch the row in place — the refresh refilters it away. */
  function applyArchived(r: string, archived: boolean) {
    const hit = items.value.find((e) => e.ref === r)
    if (hit) hit.archived = archived
  }

  /** A filing changed (live `conversation_organized` or our own
   * call): patch the row's chips in place — grouping/filtering
   * rederives from `items`. */
  function applyOrganized(r: string, projects?: string[], tags?: string[]) {
    const hit = items.value.find((e) => e.ref === r)
    if (!hit) return
    if (projects !== undefined) hit.projects = projects
    if (tags !== undefined) hit.tags = tags
  }

  /** File a conversation under project names + free-form tags. */
  async function organize(
    ref: string,
    fields: { projects?: string[]; tags?: string[] }
  ) {
    const res = await ui.track(agent.organizeConversation(ref, fields), {
      pending: `Organizing ${titleOf(ref)}…`,
      ok: `Organized ${titleOf(ref)}`,
      title: 'Organize conversation',
      key: convOpKey(ref),
    })
    if (!res) return false
    applyOrganized(res.ref ?? ref, res.projects, res.tags)
    await refresh()
    return true
  }

  /** Archive/unarchive — visual only; the refresh moves the row to
   * the other view. The exit holds a beat so the green result is
   * readable before the row leaves this list. */
  async function archive(ref: string, archived: boolean) {
    const name = titleOf(ref)
    const res = await ui.track(agent.archiveConversation(ref, archived), {
      pending: `${archived ? 'Archiving' : 'Unarchiving'} ${name}…`,
      ok: `${archived ? 'Archived' : 'Unarchived'} ${name}`,
      title: `${archived ? 'Archive' : 'Unarchive'} conversation`,
      key: convOpKey(ref),
    })
    if (!res) return false
    applyArchived(res.ref ?? ref, res.archived ?? archived)
    holdForExit(ref)
    return true
  }

  /** Deleting the current conversation is allowed: the server switches
   * first (next MRU or a new untitled one) and names it in `current`;
   * `conversation_changed` moves the chat, the answer moves the drawer
   * even if that event is late. */
  async function remove(ref: string) {
    const name = titleOf(ref)
    const res = await ui.track(agent.deleteConversation(ref), {
      pending: `Deleting ${name}…`,
      ok: `Deleted ${name}`,
      title: 'Delete conversation',
      key: convOpKey(ref),
    })
    if (!res) return false
    if (res.current && res.current.ref !== serverCurrentRef.value) {
      setServerCurrent(res.current.ref, res.current.title)
    }
    // A pinned focus on it falls back (conversation_deleted does the
    // same — whichever lands first wins, the other is a no-op).
    if (pinnedRef.value === ref) {
      await useLiveStore().focusFallback(ref, 'deleted', res.current?.ref ?? null)
    }
    holdForExit(ref)
    return true
  }

  /** Hold a just-removed/archived row in the list for a beat — the
   * green result stays readable, then the refresh drops it for real. */
  function holdForExit(ref: string) {
    leaving.add(ref)
    setTimeout(() => {
      leaving.delete(ref)
      void refresh()
    }, 800)
  }

  /** hello_ack: the server's queues + open turns replace ours. */
  function applySnapshot(
    q: Record<string, QueuedPrompt[]> | undefined,
    openTurns: { turn_id: string; ref?: string }[]
  ) {
    queued.clear()
    for (const [r, items] of Object.entries(q ?? {})) {
      if (items?.length) queued.set(r, [...items])
    }
    turnRefs.clear()
    for (const t of openTurns) if (t.ref) turnRefs.set(t.turn_id, t.ref)
  }

  function addQueued(r: string, item: QueuedPrompt) {
    const list = queued.get(r) ?? []
    if (list.some((i) => i.turn_id === item.turn_id)) return
    queued.set(r, [...list, item])
  }

  /** A turn started (or was refused): it left whichever queue had it. */
  function dropQueued(turnId: string) {
    for (const [r, list] of queued) {
      const rest = list.filter((i) => i.turn_id !== turnId)
      if (rest.length === list.length) continue
      if (rest.length) queued.set(r, rest)
      else queued.delete(r)
    }
  }

  function turnStarted(turnId: string, r: string | undefined) {
    if (r) turnRefs.set(turnId, r)
    dropQueued(turnId)
  }

  /** Returns the conversation the turn ran in, if known. */
  function turnEnded(turnId: string): string | undefined {
    const r = turnRefs.get(turnId)
    turnRefs.delete(turnId)
    dropQueued(turnId)
    return r
  }

  function isBusy(r: string): boolean {
    for (const v of turnRefs.values()) if (v === r) return true
    return false
  }

  function queuedFor(r: string | null): QueuedPrompt[] {
    return r ? queued.get(r) ?? [] : []
  }

  function titleOf(r: string): string {
    if (current.value?.ref === r && current.value.title) return current.value.title
    return items.value.find((e) => e.ref === r)?.title ?? r
  }

  return {
    items,
    activeRef,
    view,
    current,
    serverCurrentRef,
    pinnedRef,
    decoupled,
    day,
    loading,
    queued,
    turnRefs,
    applySnapshot,
    addQueued,
    dropQueued,
    turnStarted,
    turnEnded,
    isBusy,
    queuedFor,
    titleOf,
    setCurrent,
    setServerCurrent,
    setPinned,
    applyTitle,
    applyArchived,
    applyOrganized,
    organize,
    refresh,
    setView,
    create,
    resume,
    rename,
    archive,
    remove,
  }
})
