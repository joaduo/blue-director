import { computed, reactive, ref } from 'vue'
import type { SortDirection, SortToggle } from '../components/ui/SortMenu.vue'
import { formatTime } from '../utils/format'
import { isDesktop } from './useViewport'
import { useAgentChatsStore } from '../stores/agentChats'
import { useAgentsStore } from '../stores/agents'
import { planDisplayName, usePlansStore } from '../stores/plans'
import { usePlanQueuesStore } from '../stores/planQueues'
import { useSettingsStore } from '../stores/settings'
import { useUiStore } from '../stores/ui'
import type { AgentSession, PlanInfo } from '../types'

export function agentDotClass(s: AgentSession) {
  switch (s.state) {
    case 'running':
      return 'bg-amber-400 animate-pulse'
    case 'waiting_permission':
      return 'bg-sky-400 animate-pulse'
    case 'idle':
      return 'bg-emerald-400'
    case 'error':
      return 'bg-red-500'
    default:
      return 'bg-zinc-600'
  }
}

export function agentTitle(s: AgentSession) {
  if (s.plan_path) return planDisplayName(s.plan_path)
  return s.name || s.title || s.blue_id
}

export function agentTime(ts?: number | null) {
  if (!ts) return ''
  return formatTime(ts * 1000)
}

export function agentTokens(s: AgentSession) {
  const n = s.usage?.total_tokens
  if (!n) return ''
  return n >= 1000 ? `${(n / 1000).toFixed(1)}k tok` : `${n} tok`
}

export function agentStateLabel(s: AgentSession) {
  if (s.pending_permission) return 'waiting permission'
  return s.state
}

export const agentSortOptions = [
  {
    value: 'dispatch',
    label: 'Dispatch order',
    tip: 'Sessions dispatched first sit on top',
  },
  {
    value: 'activity',
    label: 'Last activity',
    tip: 'Most recently active sessions first',
  },
  {
    value: 'name',
    label: 'Name',
    tip: 'Alphabetical by session title',
  },
] as const

/** Session list of the agents drawer: search + sort/group, plus the
 * row actions (chat toggle, plan preview, follow-up, interrupt,
 * merge, delete) and their armed-two-click state. */
export function useAgentSessions(opts: { close: () => void }) {
  const agentChats = useAgentChatsStore()
  const agents = useAgentsStore()
  const plans = usePlansStore()
  const planQueues = usePlanQueuesStore()
  const settings = useSettingsStore()
  const ui = useUiStore()

  const messaging = ref<string | null>(null)
  const draft = ref('')
  const confirming = ref<string | null>(null)
  const confirmingDelete = ref<string | null>(null)
  const confirmingMerge = ref<string | null>(null)
  /** Sessions merged from this drawer — hides the button until the
   * queue re-probe flags the entry `merged`. */
  const mergedIds = reactive(new Set<string>())
  const searchOpen = ref(false)
  const query = ref('')

  const groupToggles = computed<SortToggle[]>(() => [
    {
      label: 'Group active first',
      tip: 'Running sessions pinned above finished ones',
      checked: settings.agentGroupActive,
      onToggle: () =>
        (settings.agentGroupActive = !settings.agentGroupActive),
    },
    {
      label: 'Group by conversation',
      tip: 'Sessions dispatched from the same conversation stay together',
      checked: settings.agentGroupConversation,
      onToggle: () =>
        (settings.agentGroupConversation =
          !settings.agentGroupConversation),
    },
    {
      label: 'Group by agent',
      tip: 'Sessions of the same agent kind stay together',
      checked: settings.agentGroupAgent,
      onToggle: () =>
        (settings.agentGroupAgent = !settings.agentGroupAgent),
    },
  ])

  /** Effective direction: the user's pick sticks across criteria; unset
   * falls back to each column's natural order (dispatch/name oldest or
   * A→Z first, activity newest-first). */
  function sortDir(): 'asc' | 'desc' {
    return (
      settings.agentSortDir ??
      (settings.agentSort === 'activity' ? 'desc' : 'asc')
    )
  }

  const sortDirection = computed<SortDirection>(() => ({
    ascending: sortDir() === 'asc',
    tip: 'Flip the sort direction — applies to the selected criterion and stays across column changes',
    onToggle: () =>
      (settings.agentSortDir = sortDir() === 'asc' ? 'desc' : 'asc'),
  }))

  /** Ordering inside a group and across group boundaries — each
   * comparison computes its ascending order, the direction flips it. */
  function byMode(a: AgentSession, b: AgentSession) {
    let n: number
    switch (settings.agentSort) {
      case 'activity':
        n = (a.last_activity ?? 0) - (b.last_activity ?? 0)
        break
      case 'name':
        n = agentTitle(a).localeCompare(agentTitle(b))
        break
      default:
        n =
          (a.created_at ?? a.last_activity ?? 0) -
          (b.created_at ?? b.last_activity ?? 0)
    }
    return sortDir() === 'asc' ? n : -n
  }

  /** Grouping toggles stack in a fixed order — active, conversation,
   * agent — and the sort criterion applies inside each group. The
   * active-first pin is semantic (the toggle says "first"); the other
   * group orderings follow the direction like the criterion does. */
  const sorted = computed(() => {
    const items = [...agents.items]
    const dir = sortDir() === 'asc' ? 1 : -1
    const convFirst = new Map<string, number>()
    if (settings.agentGroupConversation) {
      for (const s of items) {
        const ref = s.conversation?.ref
        if (!ref) continue
        const t = s.created_at ?? s.last_activity ?? 0
        const cur = convFirst.get(ref)
        if (cur === undefined || t < cur) convFirst.set(ref, t)
      }
    }
    return items.sort((a, b) => {
      if (settings.agentGroupActive) {
        const d = Number(a.done) - Number(b.done)
        if (d) return d
      }
      if (settings.agentGroupConversation) {
        const ra = a.conversation?.ref
        const rb = b.conversation?.ref
        if (ra !== rb) {
          if (ra == null) return 1
          if (rb == null) return -1
          const d = (convFirst.get(ra) ?? 0) - (convFirst.get(rb) ?? 0)
          if (d) return d * dir
        }
      }
      if (settings.agentGroupAgent) {
        const d = a.agent.localeCompare(b.agent)
        if (d) return d * dir
      }
      return byMode(a, b)
    })
  })

  /** Text filter on top of the sort — matches the visible session
   * title (plan name first) and the agent kind. */
  const filtered = computed(() => {
    const q = query.value.trim().toLowerCase()
    if (!q) return sorted.value
    return sorted.value.filter(
      (s) =>
        agentTitle(s).toLowerCase().includes(q) ||
        s.agent.toLowerCase().includes(q)
    )
  })

  function toggleSearch() {
    searchOpen.value = !searchOpen.value
    if (!searchOpen.value) query.value = ''
  }

  /** On desktop the drawer stays open on select — sessions can be
   * hopped without re-opening; on mobile it collapses to reveal the
   * chat. */
  function closeOnMobile() {
    if (!isDesktop()) opts.close()
  }

  function openChat(s: AgentSession) {
    if (agentChats.toggleChat(s)) closeOnMobile()
  }

  /** The draft behind the session's assigned plan — the journal's
   * `plan_path` may be the checkout's copy, so the file is looked up in
   * `plans_dir` by filename (the same mapping the origin link uses). */
  function draftOf(s: AgentSession): PlanInfo | null {
    const name = s.plan_path?.split('/').pop()
    if (!name) return null
    return (
      plans.groups
        .flatMap((g) => g.plans)
        .find((p) => p.path.split('/').pop() === name) ?? null
    )
  }

  /** Show the session's assigned plan in the detail column right of
   * the drawer — the shared `PlanDetailDrawer` driven by
   * `plans.preview`, same as a plan-row pick elsewhere. A second click
   * on the same session closes the column. */
  function viewPlan(s: AgentSession) {
    const p = draftOf(s)
    if (!p) {
      ui.toast('Plan draft not found', 'error')
      return
    }
    if (plans.preview?.path === p.path) {
      plans.preview = null
      return
    }
    void plans.open(p)
  }

  function toggleMessage(s: AgentSession) {
    messaging.value = messaging.value === s.blue_id ? null : s.blue_id
    draft.value = ''
  }

  function closeMessage() {
    messaging.value = null
  }

  async function send(s: AgentSession) {
    const text = draft.value.trim()
    if (!text) return
    messaging.value = null
    draft.value = ''
    try {
      await agents.send(s.blue_id, text)
    } catch (e) {
      ui.toast(`Message failed: ${e}`, 'error')
    }
  }

  async function interrupt(s: AgentSession) {
    if (confirming.value !== s.blue_id) {
      confirming.value = s.blue_id
      return
    }
    confirming.value = null
    // The tracked interrupt reports its own outcome.
    await agents.interrupt(s.blue_id)
  }

  /** Same gate as the agent chat's merge card: a successful finish not
   * yet on main (the queue entry's `merged` flag is the re-probed truth;
   * sessions the queue doesn't know stay mergeable — the endpoint
   * refuses with the reason). Running sessions get the interrupt icon
   * instead. */
  function mergeable(s: AgentSession) {
    return (
      s.done &&
      s.state === 'idle' &&
      !mergedIds.has(s.blue_id) &&
      planQueues.entryForSession(s.blue_id, s.dispatch_id)?.merged !== true
    )
  }

  /** Two-step merge, like interrupt/delete: first click arms, second
   * posts the session merge — project and checkout resolve server-side
   * (checkout-claim gated; refusals land as error toasts inside
   * `mergeSession`). */
  async function merge(s: AgentSession) {
    if (confirmingMerge.value !== s.blue_id) {
      confirmingMerge.value = s.blue_id
      return
    }
    confirmingMerge.value = null
    if (await agents.mergeSession(s.blue_id)) {
      mergedIds.add(s.blue_id)
      void planQueues.refresh()
    }
  }

  /** Two-step delete, like interrupt: first click arms, second purges
   * the session for real (server-side `agent_delete` — journal, index
   * and CLI-side state). Only finished sessions show it; a session that
   * started a turn meanwhile is refused server-side. */
  async function remove(s: AgentSession) {
    if (confirmingDelete.value !== s.blue_id) {
      confirmingDelete.value = s.blue_id
      return
    }
    confirmingDelete.value = null
    // The tracked remove reports its own outcome and holds the row
    // briefly so the green result is readable before it exits.
    if (await agents.remove(s.blue_id)) agentChats.closeChat(s.blue_id)
  }

  return {
    messaging,
    draft,
    confirming,
    confirmingDelete,
    confirmingMerge,
    searchOpen,
    query,
    sortOptions: agentSortOptions,
    groupToggles,
    sortDirection,
    filtered,
    toggleSearch,
    openChat,
    draftOf,
    viewPlan,
    toggleMessage,
    closeMessage,
    send,
    interrupt,
    mergeable,
    merge,
    remove,
  }
}
