import { computed, ref } from 'vue'
import type { SortToggle } from '../components/ui/SortMenu.vue'
import { formatTimeSeconds } from '../utils/format'
import { isDesktop } from './useViewport'
import { useAgentChatsStore } from '../stores/agentChats'
import { usePlanQueuesStore } from '../stores/planQueues'
import {
  actionGerunds,
  useProjectTreeStore,
} from '../stores/projectTree'
import { useSettingsStore } from '../stores/settings'
import type {
  PlanQueueEntry,
  PlanQueueLane,
  ProjectCheckout,
  ProjectOverview,
} from '../types'

export const projectSortOptions = [
  {
    value: 'name',
    label: 'Name',
    tip: 'Alphabetical by project name',
  },
] as const

/** A checkout an agent is (or was just) working on. */
export function checkoutActive(c: ProjectCheckout): boolean {
  return c.busy || c.sessions.length > 0
}

/** A row whose live probe is still in flight (skeleton tier). */
export function probePending(
  p: ProjectOverview,
  c?: ProjectCheckout
): boolean {
  if (p.probe_error) return false
  return c ? c.probed === false : p.probed === false
}

/** Flattened tree rows with level compression: a project with a
 * single checkout folds the worktree level into its own row; a lane
 * with a single entry shows the plan directly under the checkout. */
export interface ProjectTreeRow {
  key: string
  kind: 'project' | 'checkout' | 'queue' | 'plan'
  depth: number
  p: ProjectOverview
  c?: ProjectCheckout
  lane?: PlanQueueLane
  e?: PlanQueueEntry
}

/** Rows that fold a level into themselves still need a chevron when
 * the folded level has children. */
export function rowHasChildren(r: ProjectTreeRow): boolean {
  if (r.kind === 'project') {
    if (r.p.checkouts.length > 1) return true
    return !!r.c?.queue?.entries.length
  }
  if (r.kind === 'checkout') return !!r.c?.queue?.entries.length
  if (r.kind === 'queue') return true
  return false
}

export function shortHead(c?: ProjectCheckout): string {
  return (c?.head || '').slice(0, 7)
}

/** A repo op running on the row, as a gerund label — the row itself
 * reports what is happening while `busy` freezes the actions menu. */
export function runningLabel(p: ProjectOverview, c: ProjectCheckout) {
  const tree = useProjectTreeStore()
  const op = tree.runningOp(p.name, c.name)
  return op ? (actionGerunds[op] ?? op) : null
}

/** Claim line under a checkout: who claimed it and when the agent
 * finished — the actions' enabler. */
export function claimLine(c: ProjectCheckout): string {
  const cl = c.claim
  if (!cl) return 'no agent claim'
  const who = cl.blue_id || 'agent'
  if (!cl.finished_at) return `claimed by ${who} — running`
  return `claimed by ${who} · ${formatTimeSeconds(cl.finished_at)}`
}

/** The live session behind a queue entry's blue_id, if still on the
 * checkout. */
export function sessionOf(
  c: ProjectCheckout | undefined,
  e: PlanQueueEntry
) {
  return c?.sessions.find((s) => s.blue_id === e.blue_id) ?? null
}

/** The session a checkout row's console button opens — the live one
 * if any, else the most recent; also the button's `:active` ref. */
export function checkoutSession(c: ProjectCheckout | undefined) {
  return (
    c?.sessions.find(
      (x) => x.state === 'running' || x.state === 'waiting_permission'
    ) ?? c?.sessions[0]
  )
}

/** The projects drawer's tree list: search + the active-first toggle,
 * the flattened level-compressed rows, and the open-chat/open-detail
 * actions. */
export function useProjectRows(opts: { close: () => void }) {
  const tree = useProjectTreeStore()
  const agentChats = useAgentChatsStore()
  const settings = useSettingsStore()

  const searchOpen = ref(false)
  const query = ref('')

  const sortToggles = computed<SortToggle[]>(() => [
    {
      label: 'Active checkouts first',
      tip: 'Checkouts with a live agent session sort above idle ones',
      checked: settings.projectActiveFirst,
      onToggle: () =>
        (settings.projectActiveFirst = !settings.projectActiveFirst),
    },
  ])

  function toggleSearch() {
    searchOpen.value = !searchOpen.value
    if (!searchOpen.value) query.value = ''
  }

  /** Projects alphabetical; the query keeps a project when its name or
   * any of its checkouts' matches (checkout-only hits narrow the list),
   * and the toggle floats active checkouts up inside their project. */
  const filteredProjects = computed<ProjectOverview[]>(() => {
    const q = query.value.trim().toLowerCase()
    const out: ProjectOverview[] = []
    for (const p of tree.projects) {
      const pHit = !q || p.name.toLowerCase().includes(q)
      let checkouts =
        q && !pHit
          ? p.checkouts.filter((c) => c.name.toLowerCase().includes(q))
          : p.checkouts
      if (!pHit && !checkouts.length) continue
      if (settings.projectActiveFirst) {
        checkouts = [...checkouts].sort(
          (a, b) => Number(checkoutActive(b)) - Number(checkoutActive(a))
        )
      }
      out.push({ ...p, checkouts })
    }
    return out.sort((a, b) => a.name.localeCompare(b.name))
  })

  const rows = computed<ProjectTreeRow[]>(() => {
    const out: ProjectTreeRow[] = []
    for (const p of filteredProjects.value) {
      const pKey = `p:${p.name}`
      const single = p.checkouts.length === 1
      out.push({
        key: pKey,
        kind: 'project',
        depth: 0,
        p,
        c: single ? p.checkouts[0] : undefined,
      })
      if (tree.isCollapsed(pKey)) continue
      for (const c of p.checkouts) {
        const cKey = `${pKey}/c:${c.name}`
        if (!single) {
          out.push({ key: cKey, kind: 'checkout', depth: 1, p, c })
          if (tree.isCollapsed(cKey)) continue
        }
        const lane = c.queue
        if (!lane || !lane.entries.length) continue
        const qKey = `${single ? pKey : cKey}/q`
        const qDepth = single ? 1 : 2
        if (lane.entries.length === 1) {
          out.push({ key: qKey, kind: 'plan', depth: qDepth, p, c, lane, e: lane.entries[0] })
          continue
        }
        out.push({ key: qKey, kind: 'queue', depth: qDepth, p, c, lane })
        if (tree.isCollapsed(qKey)) continue
        for (const e of lane.entries) {
          out.push({
            key: `${qKey}/${e.id}`,
            kind: 'plan',
            depth: qDepth + 1,
            p,
            c,
            lane,
            e,
          })
        }
      }
    }
    return out
  })

  /** On desktop the drawer stays open — the chat stacks as a column
   * beside it; on mobile it collapses to reveal the chat. */
  function closeOnMobile() {
    if (!isDesktop()) opts.close()
  }

  function openAgent(c: ProjectCheckout | undefined, e: PlanQueueEntry) {
    const s = sessionOf(c, e)
    if (!e.blue_id) return
    if (
      agentChats.toggleChat({
        blue_id: e.blue_id,
        agent: s?.agent ?? e.agent,
        name: s?.name,
        plan_path: e.plan_path,
        project: e.project,
      })
    ) {
      closeOnMobile()
    }
  }

  function openCheckoutAgent(c: ProjectCheckout | undefined) {
    const s = checkoutSession(c)
    if (!s) return
    if (
      agentChats.toggleChat({
        blue_id: s.blue_id,
        agent: s.agent,
        name: s.name,
        plan_path: s.plan_path,
      })
    ) {
      closeOnMobile()
    }
  }

  /** Re-clicking the open row closes the detail column instead of
   * re-fetching it; a different row still switches. */
  function openEntry(r: ProjectTreeRow) {
    if (!r.lane || !r.e) return
    if (tree.detail?.entry.id === r.e.id) {
      tree.closeDetail()
      return
    }
    void tree.openEntry(r.lane.key, r.e.id)
  }

  return {
    searchOpen,
    query,
    sortOptions: projectSortOptions,
    sortToggles,
    toggleSearch,
    filteredProjects,
    rows,
    closeOnMobile,
    openAgent,
    openCheckoutAgent,
    openEntry,
  }
}
