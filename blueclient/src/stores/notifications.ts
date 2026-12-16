import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import { killProcesses } from '../services/api/agents'
import { useUiStore } from './ui'

/** One process a sweep reported — the sidecar's
 * `leftover_processes` journal payload fields. */
export interface LeftoverProcess {
  pid: number
  ppid?: number
  user?: string
  start?: string
  kind?: string
  ports?: number[]
  cmd?: string
}

/** In-memory notification — nothing persists server-side; a reload
 * drops them (the journal keeps the durable record). */
export interface AppNotification {
  id: number
  /** Bus event type that produced it ('agent_leftover_processes',
   * 'op_result' for a settled local op). */
  type: string
  /** `op_result` outcome — colors the drawer's marker. */
  kind?: 'success' | 'error'
  title: string
  detail?: string
  ts: number
  read: boolean
  project?: string
  blueId?: string
  /** Plan the entry can link back to (op_result entries). */
  plan_path?: string
  agentUser?: string
  scope?: string
  processes?: LeftoverProcess[]
  /** Kill request state — pid -> sidecar-verified status. */
  killing?: boolean
  killResult?: Record<string, string>
}

const MAX_ITEMS = 50
let nextId = 1

/** The generic notifications drawer — a ring of pushed bus-event
 * notices with per-notification actions (kill for leftover procs). */
export const useNotificationsStore = defineStore('notifications', () => {
  const items = ref<AppNotification[]>([])

  const unread = computed(
    () => items.value.filter((n) => !n.read).length
  )

  function push(n: Omit<AppNotification, 'id' | 'ts' | 'read'>) {
    items.value.unshift({ ...n, id: nextId++, ts: Date.now(), read: false })
    if (items.value.length > MAX_ITEMS) items.value.splice(MAX_ITEMS)
  }

  function markAllRead() {
    for (const n of items.value) n.read = true
  }

  function dismiss(id: number) {
    items.value = items.value.filter((n) => n.id !== id)
  }

  function clear() {
    items.value = []
  }

  /** Kill exactly the pids this notification reported — routed to
   * the project's sidecar, which re-verifies each pid's start-time
   * before signalling. Per-pid statuses land on `killResult`. */
  async function kill(n: AppNotification) {
    if (!n.processes?.length || n.killing) return
    n.killing = true
    try {
      const res = await killProcesses(n.project, n.processes)
      const out: Record<string, string> = {}
      for (const r of res.results ?? []) {
        out[String(r.pid)] = String(r.status ?? 'error')
      }
      n.killResult = out
    } catch (e) {
      useUiStore().toast(`Kill failed: ${e}`, 'error')
    } finally {
      n.killing = false
    }
  }

  return { items, unread, push, markAllRead, dismiss, clear, kill }
})
