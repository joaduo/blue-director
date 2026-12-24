import { defineStore } from 'pinia'
import { reactive, ref } from 'vue'
import { apiErrorText } from '../services/api'
import { useNotificationsStore } from './notifications'

export type Drawer =
  | 'conversations'
  | 'projects'
  | 'agents'
  | 'plans'
  | 'mentions'
  | 'bookmarks'
  | 'search'
  | 'notifications'
  | 'settings'
  | null

export type ToastKind = 'info' | 'success' | 'error' | 'pending'

export interface Toast {
  id: number
  text: string
  kind: ToastKind
  /** Optional inline action (e.g. "Merge to main" on an agent-finish
   * toast) — runs once, then the toast dismisses. */
  action?: { label: string; run: () => void }
}

/** A row/control's op lifecycle — amber while in flight, green on
 * success (auto-clears), red on failure (stays until the next op on
 * the same key). Keys name the surface: `conv:<ref>`,
 * `agent:<blue_id>`, `plan:<path>`, `queue:<entry id>`,
 * `lane:<lane key>`, `checkout:<project>:<checkout>`. */
export interface OpState {
  phase: 'pending' | 'ok' | 'error'
  text: string
}

/** Optional refs a tracked op's notifications-drawer entry carries so
 * it can link back to the agent chat or plan. */
export interface TrackRefs {
  project?: string | null
  blueId?: string | null
  plan_path?: string | null
}

export interface TrackOpts<T = unknown> {
  /** Gerund line while in flight — the pending toast's and the row's
   * amber status text ("Deleting conversation…"). */
  pending: string
  /** Settled-success line — green toast + green row status. */
  ok: string | ((r: T) => string)
  /** Short op name — error toasts prefix it ("<title> failed: …")
   * and it titles the notifications-drawer entry. Defaults to the
   * pending text. */
  title?: string
  /** `ui.op` key carrying the near-action result on a row/control. */
  key?: string
  /** Routine op — fully silent: no pending toast, no pending row
   * state, and no success surfaces at all (the visible change is the
   * feedback). Failures stay loud either way. */
  quiet?: boolean
  /** Refs the drawer entry links back with. */
  refs?: TrackRefs
  /** Extra error surface (an inline feedback line) — the toast and
   * the drawer entry still happen. */
  onError?: (message: string) => void
}

const TOAST_MS = 4000
/** How long a row's green success stays readable before it fades. */
const OP_OK_MS = 3000

let toastId = 1

export const useUiStore = defineStore('ui', () => {
  const drawer = ref<Drawer>(null)
  /** Floating bookmarks panel — an overlay above the docked drawer
   * column, independent of `drawer`: while unpinned the bookmarks
   * drawer renders here so another drawer can open beneath it.
   * `settings.bookmarksPinned` picks which slot the rail toggle
   * drives (pinning migrates an open panel to `drawer`). */
  const bookmarksFloatOpen = ref(false)
  const toasts = ref<Toast[]>([])
  /** Secretary chat has unseen messages while an agent chat is on
   * stage — recolors the conversations rail button. */
  const unreadSecretary = ref(false)
  /** Near-action op results by surface key — `ui.op(key)` reads one. */
  const ops = reactive(new Map<string, OpState>())

  function toggleDrawer(d: Exclude<Drawer, null>) {
    drawer.value = drawer.value === d ? null : d
  }

  /** Push a toast; returns its id so the caller can morph or dismiss
   * it later (a `pending` toast stays until then). */
  function toast(
    text: string,
    kind: ToastKind = 'info',
    action?: Toast['action']
  ): number {
    const t = { id: toastId++, text, kind, action }
    toasts.value.push(t)
    if (kind !== 'pending') {
      setTimeout(() => dismissToast(t.id), TOAST_MS)
    }
    return t.id
  }

  /** Dismiss early — the action button ends its toast's timer, and a
   * settled op drops a pending toast it doesn't morph. */
  function dismissToast(id: number) {
    toasts.value = toasts.value.filter((x) => x.id !== id)
  }

  /** Morph a toast in place — the pending spinner becomes the result
   * toast (a real kind restarts the auto-dismiss timer). */
  function updateToast(id: number, text: string, kind: ToastKind) {
    toasts.value = toasts.value.map((t) =>
      t.id === id ? { ...t, text, kind } : t
    )
    if (kind !== 'pending') {
      setTimeout(() => dismissToast(id), TOAST_MS)
    }
  }

  /** The near-action state under a key — undefined when idle. */
  function op(key: string): OpState | undefined {
    return ops.get(key)
  }

  function setOp(key: string, phase: OpState['phase'], text: string) {
    ops.set(key, { phase, text })
  }

  /** A settled op lands in the notifications drawer — the in-app
   * record the user can revisit after the toast is gone. Pending ops
   * don't spam it, only outcomes. */
  function notify(
    kind: 'success' | 'error',
    title: string,
    detail: string,
    refs?: TrackRefs
  ) {
    useNotificationsStore().push({
      type: 'op_result',
      kind,
      title,
      detail,
      project: refs?.project ?? undefined,
      blueId: refs?.blueId ?? undefined,
      plan_path: refs?.plan_path ?? undefined,
    })
  }

  /** Wrap an awaited mutation so pending → success/error is
   * mechanical: a `pending` toast on the spot (morphed into the
   * result toast on settle), the row's `ui.op` status line when a
   * `key` is given, and one `op_result` notifications entry per
   * outcome. Quiet ops show none of that — nothing while in flight,
   * nothing on success; only a failure surfaces (fresh error toast,
   * red row state when keyed, drawer entry). Resolves `undefined` on
   * failure — the awaiter branches on result vs failure. */
  async function track<T>(
    work: Promise<T>,
    o: TrackOpts<T>
  ): Promise<T | undefined> {
    const label = o.title ?? o.pending
    const fail = (e: unknown, pendingId: number | null) => {
      const text = `${label} failed: ${apiErrorText(e)}`
      // A quiet op had no pending toast to morph — push a fresh one.
      if (pendingId == null) toast(text, 'error')
      else updateToast(pendingId, text, 'error')
      if (o.key) setOp(o.key, 'error', text)
      notify('error', label, text, o.refs)
      o.onError?.(text)
    }
    const pendingId = o.quiet ? null : toast(o.pending, 'pending')
    if (o.key) {
      // A retry on the same key clears the previous result first —
      // quiet ops then stay blank while in flight.
      if (o.quiet) ops.delete(o.key)
      else setOp(o.key, 'pending', o.pending)
    }
    try {
      const r = await work
      // Routine op settled — the switch itself is the feedback.
      if (o.quiet || pendingId == null) return r
      const text = typeof o.ok === 'function' ? o.ok(r) : o.ok
      updateToast(pendingId, text, 'success')
      if (o.key) {
        setOp(o.key, 'ok', text)
        const key = o.key
        setTimeout(() => {
          if (ops.get(key)?.phase === 'ok') ops.delete(key)
        }, OP_OK_MS)
      }
      notify('success', label, text, o.refs)
      return r
    } catch (e) {
      fail(e, pendingId)
      return undefined
    }
  }

  return {
    drawer,
    bookmarksFloatOpen,
    toasts,
    unreadSecretary,
    ops,
    toggleDrawer,
    toast,
    dismissToast,
    updateToast,
    op,
    setOp,
    track,
  }
})
