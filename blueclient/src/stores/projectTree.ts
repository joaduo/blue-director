import { defineStore } from 'pinia'
import { ref } from 'vue'
import { agent } from '../services/api'
import { useUiStore } from './ui'
import type {
  PlanQueueEntryDetail,
  PlanQueueLane,
  ProjectCheckout,
  ProjectOverview,
} from '../types'

const isProbed = (x?: { probed?: boolean }) => !!x && x.probed !== false

/** Gerund per checkout action — the running op's row/menu label. */
export const actionGerunds: Record<string, string> = {
  sync: 'syncing…',
  merge: 'merging…',
  finalize: 'merging and syncing…',
  cleanup: 'returning to main…',
  archive_dirty: 'archiving…',
}

/** Op-result key for a checkout row's status line (`ui.op`). */
export function checkoutOpKey(project: string, checkout: string): string {
  return `checkout:${project}:${checkout}`
}

/** Skeleton checkout → a renderable row: live fields defaulted, the
 * actions gate closed until the probe lands. */
function pendingCheckout(c: Partial<ProjectCheckout>): ProjectCheckout {
  return {
    provisioned: false,
    busy: false,
    sessions: [],
    actions: { enabled: false, reason: 'probing live git state…' },
    ...c,
    probed: false,
  } as ProjectCheckout
}

/** Skeleton lanes carry no `merged` probe — keep the last known one
 * per entry so the badges don't blink while the detail is in flight. */
function carryMerged(
  next?: PlanQueueLane | null,
  prev?: PlanQueueLane | null
): PlanQueueLane | null | undefined {
  if (!next || !prev) return next
  const merged = new Map(prev.entries.map((e) => [e.id, e.merged]))
  return {
    ...next,
    entries: next.entries.map((e) =>
      e.merged === undefined ? { ...e, merged: merged.get(e.id) } : e
    ),
  }
}

/** Fold a fresh skeleton over the current list: new rows render as
 * pending; rows already probed keep their live fields (refreshed
 * queue + claim) until their new detail replaces them — a bus-driven
 * re-ask must not flash the whole drawer back to pending. */
function mergeSkeleton(
  prev: ProjectOverview[],
  next: ProjectOverview[]
): ProjectOverview[] {
  const old = new Map(prev.map((p) => [p.name, p]))
  return next.map((sk) => {
    const o = old.get(sk.name)
    const checkouts = sk.checkouts.map((c) => {
      const oc = o?.checkouts.find((x) => x.name === c.name)
      if (!isProbed(oc)) return pendingCheckout(c)
      return {
        ...oc!,
        queue: carryMerged(c.queue, oc!.queue),
        claim: c.claim,
      }
    })
    if (!isProbed(o)) return { ...sk, checkouts }
    return {
      ...o!,
      ...sk,
      // Sidecar-probed projects have no skeleton checkouts.
      checkouts: sk.checkouts.length ? checkouts : o!.checkouts,
      probed: true,
    }
  })
}

/** The projects drawer's data — project → checkouts → queue → plan.
 * Nothing cached: `refresh` re-asks the server (git state is probed
 * per call) and live events re-trigger it while the drawer is open. */
export const useProjectTreeStore = defineStore('projectTree', () => {
  const projects = ref<ProjectOverview[]>([])
  const loading = ref(false)
  /** Node keys the user collapsed — everything else stays expanded. */
  const collapsed = ref<Set<string>>(new Set())
  /** Checkout keys armed for a second-click sync/merge. */
  const confirming = ref<string | null>(null)
  const busy = ref(false)
  /** The in-flight repo op — `${project}:${checkout}:${action}`,
   * same key shape as `confirming`; drives the row's spinner while
   * `busy` keeps the one-op-at-a-time gate. */
  const running = ref<string | null>(null)
  /** Selected plan detail — renders the right-side column. */
  const detail = ref<PlanQueueEntryDetail | null>(null)
  const detailLoading = ref(false)
  const ui = useUiStore()

  /** The in-flight overview stream — one per refresh; a new refresh
   * (or `cancel`, on drawer close) aborts it. */
  let stream: AbortController | null = null
  /** One toast per failure streak, not per bus-driven re-ask. */
  let streamErrorShown = false

  /** Progressive load: the skeleton renders the tree at once, each
   * project's live probe replaces its row as it lands. */
  async function refresh() {
    stream?.abort()
    const ctrl = new AbortController()
    stream = ctrl
    loading.value = true
    let got = false
    let done = false
    try {
      await agent.projectsOverviewStream((event, data) => {
        if (ctrl.signal.aborted) return
        got = true
        if (event === 'skeleton') {
          const d = data as { projects: ProjectOverview[] }
          projects.value = mergeSkeleton(projects.value, d.projects)
        } else if (event === 'project') {
          const p = (data as { project: ProjectOverview }).project
          if (p.probe_error) {
            p.checkouts = p.checkouts.map((c) =>
              isProbed(c) ? c : pendingCheckout(c)
            )
          }
          projects.value = projects.value.map((x) =>
            x.name === p.name ? p : x
          )
        } else if (event === 'done') {
          done = true
        }
      }, ctrl.signal)
      if (!done) throw new Error('stream closed before done')
      streamErrorShown = false
    } catch (e) {
      if (ctrl.signal.aborted) return
      if (!got) {
        // Older server without the stream — one-shot overview.
        try {
          projects.value = (await agent.projectsOverview()).projects
        } catch {
          projects.value = []
        }
        return
      }
      // Keep what arrived; rows still pending stop spinning.
      projects.value = projects.value.map((p) =>
        isProbed(p) ? p : { ...p, probe_error: String(e) }
      )
      if (!streamErrorShown) {
        streamErrorShown = true
        ui.toast(`Projects: live probe interrupted — ${e}`, 'error')
      }
    } finally {
      if (stream === ctrl) {
        stream = null
        loading.value = false
      }
    }
  }

  /** Abort the in-flight stream (drawer closed). */
  function cancel() {
    stream?.abort()
    stream = null
    loading.value = false
  }

  function toggle(key: string) {
    const s = new Set(collapsed.value)
    if (s.has(key)) s.delete(key)
    else s.add(key)
    collapsed.value = s
  }

  function isCollapsed(key: string) {
    return collapsed.value.has(key)
  }

  async function openEntry(key: string, entryId: string) {
    detailLoading.value = true
    detail.value = null
    try {
      detail.value = await agent.planQueueEntry(key, entryId)
    } catch (e) {
      ui.toast(`Open plan failed: ${e}`, 'error')
    } finally {
      detailLoading.value = false
    }
  }

  function closeDetail() {
    detail.value = null
  }

  /** The repo op in flight on a checkout — the action name
   * (`sync`/`merge`/`finalize`/`archive_dirty`), or null. */
  function runningOp(project: string, checkout: string): string | null {
    const prefix = `${project}:${checkout}:`
    return running.value?.startsWith(prefix)
      ? running.value.slice(prefix.length)
      : null
  }

  /** Two-step checkout action: first call arms, second executes. */
  async function action(
    project: string,
    c: ProjectCheckout,
    a: 'sync' | 'merge' | 'finalize' | 'cleanup' | 'archive_dirty'
  ) {
    const arm = `${project}:${c.name}:${a}`
    if (confirming.value !== arm) {
      confirming.value = arm
      return false
    }
    confirming.value = null
    busy.value = true
    running.value = arm
    const okTexts: Record<string, string> = {
      sync: 'branch synced to the main repo',
      merge: 'branch merged to the main repo',
      finalize: 'branch merged and synced',
      cleanup: 'returned to the default branch',
    }
    try {
      const work =
        a === 'sync'
          ? agent.checkoutSync(project, c.name)
          : a === 'merge'
            ? agent.checkoutMerge(project, c.name)
            : a === 'finalize'
              ? agent.checkoutFinalize(project, c.name)
              : a === 'cleanup'
                ? agent.checkoutCleanup(project, c.name)
                : agent.checkoutArchiveDirty(project, c.name)
      const res = await ui.track(work, {
        pending: `${c.name}: ${actionGerunds[a]}`,
        ok:
          a === 'archive_dirty'
            ? (r: { archive_branch?: string }) =>
                `${c.name}: dirty work archived to ${
                  r.archive_branch || 'archive branch'
                }`
            : `${c.name}: ${okTexts[a]}`,
        title: `${a === 'archive_dirty' ? 'Archive' : a[0].toUpperCase() + a.slice(1)} ${c.name}`,
        key: checkoutOpKey(project, c.name),
        refs: { project },
      })
      if (res === undefined) return true
    } finally {
      busy.value = false
      running.value = null
      await refresh()
    }
    return true
  }

  return {
    projects,
    loading,
    collapsed,
    confirming,
    busy,
    running,
    runningOp,
    detail,
    detailLoading,
    refresh,
    cancel,
    toggle,
    isCollapsed,
    openEntry,
    closeDetail,
    action,
  }
})
