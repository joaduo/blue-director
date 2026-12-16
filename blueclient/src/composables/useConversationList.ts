import { computed, reactive, ref, watch } from 'vue'
import type { SortDirection, SortToggle } from '../components/ui/SortMenu.vue'
import type { MenuItem } from '../components/ui/ContextMenu.vue'
import { isDesktop } from './useViewport'
import { useAgentChatsStore } from '../stores/agentChats'
import { useAgentsStore } from '../stores/agents'
import { useConversationsStore } from '../stores/conversations'
import { usePlansStore } from '../stores/plans'
import { useSettingsStore } from '../stores/settings'
import type { ConvEntry, PlanInfo } from '../types'

export const convSortOptions = [
  {
    value: 'opened',
    label: 'Last opened',
    tip: 'Most recently opened first — stable, only moves when you switch conversations',
  },
  {
    value: 'activity',
    label: 'Last activity',
    tip: 'Most recently used conversations first — jumps when messages land',
  },
  {
    value: 'name',
    label: 'Name',
    tip: 'Alphabetical by conversation title',
  },
  {
    value: 'created',
    label: 'Created',
    tip: 'Newest conversations first',
  },
] as const

/** Dispatch state of a conversation's plan drafts: 'all' = it has
 * drafts and every one is dispatched, 'some' = a mix, 'none' = no
 * drafts or none dispatched. */
export type PlanStatus = 'all' | 'some' | 'none'

export const CONV_GROUP_DEFS = [
  {
    key: 'all',
    label: 'All dispatched',
    tip: 'Every plan draft here is dispatched (done or running)',
  },
  {
    key: 'some',
    label: 'Partially dispatched',
    tip: 'A mix of dispatched and undispatched plan drafts',
  },
  {
    key: 'none',
    label: 'No dispatches',
    tip: 'No dispatched plans — or no plan drafts at all',
  },
] as const

export interface ConvSection {
  key: string
  label: string | null
  tip: string | null
  /** The project a section buckets by (null on every other section
   * kind) — drives the "new conversation here" button. */
  project: string | null
  items: ConvEntry[]
}

export function convBase(p: string) {
  return p.split('/').pop()
}

export function convDay(ref: string) {
  return ref.split('#')[0]
}

/** The conversations drawer's list state: search + chip filters,
 * sort/group sections, and the row actions (resume/create, rename,
 * archive, delete, organize, plan-drafts branch). */
export function useConversationList(opts: { close: () => void }) {
  const convs = useConversationsStore()
  const plans = usePlansStore()
  const agents = useAgentsStore()
  const agentChats = useAgentChatsStore()
  const settings = useSettingsStore()

  const searchOpen = ref(false)
  const query = ref('')
  /** Chip filters — click a row's project/tag chip to narrow the list,
   * click the active pill to clear. */
  const projectFilter = ref<string | null>(null)
  const tagFilter = ref<string | null>(null)
  /** The "Organize…" popover: which conversation + where to open. */
  const organizeFor = ref<{ x: number; y: number; conv: ConvEntry } | null>(
    null
  )

  /** The two groupings are alternatives — picking one turns the other
   * off (they can't nest). */
  const groupToggles = computed<SortToggle[]>(() => [
    {
      label: 'Group by project',
      tip: 'Section conversations by project filing — one under several projects repeats in each section',
      checked: settings.convGroupProjects,
      onToggle: () => {
        settings.convGroupProjects = !settings.convGroupProjects
        if (settings.convGroupProjects) settings.convGroupPlans = false
      },
    },
    {
      label: 'Group by plan status',
      tip: 'Section conversations by dispatch state — all, some or none of their plan drafts dispatched',
      checked: settings.convGroupPlans,
      onToggle: () => {
        settings.convGroupPlans = !settings.convGroupPlans
        if (settings.convGroupPlans) settings.convGroupProjects = false
      },
    },
  ])

  /** Effective direction: the user's pick sticks across criteria; unset
   * falls back to each column's natural order (name A→Z, the rest
   * newest-first). */
  function sortDir(): 'asc' | 'desc' {
    return (
      settings.convSortDir ??
      (settings.convSort === 'name' ? 'asc' : 'desc')
    )
  }

  const sortDirection = computed<SortDirection>(() => ({
    ascending: sortDir() === 'asc',
    tip: 'Flip the sort direction — applies to the selected criterion and stays across column changes',
    onToggle: () =>
      (settings.convSortDir = sortDir() === 'asc' ? 'desc' : 'asc'),
  }))

  /** Ordering shared by the flat list and the group sections — each
   * column computes its ascending order, the direction flips it. */
  function cmp(a: ConvEntry, b: ConvEntry): number {
    let n: number
    switch (settings.convSort) {
      case 'name':
        n = (a.title ?? '').localeCompare(b.title ?? '')
        break
      case 'created':
        n = (a.created_at ?? '').localeCompare(b.created_at ?? '')
        break
      case 'activity':
        n = (a.last_used_at ?? a.last_ts ?? '').localeCompare(
          b.last_used_at ?? b.last_ts ?? ''
        )
        break
      default:
        // 'opened': unstamped conversations fall back to activity.
        n =
          (settings.convOpenedAt[a.ref] ?? 0) -
            (settings.convOpenedAt[b.ref] ?? 0) ||
          (a.last_used_at ?? a.last_ts ?? '').localeCompare(
            b.last_used_at ?? b.last_ts ?? ''
          )
    }
    return sortDir() === 'asc' ? n : -n
  }

  const sorted = computed(() => [...convs.items].sort(cmp))

  /** Text + chip filters on top of the sort — the title, the ref, the
   * filing chips and the names of the plan drafts hanging off the
   * conversation. */
  const filtered = computed(() => {
    let list = sorted.value
    if (projectFilter.value) {
      list = list.filter((c) =>
        (c.projects ?? []).includes(projectFilter.value!)
      )
    }
    if (tagFilter.value) {
      list = list.filter((c) => (c.tags ?? []).includes(tagFilter.value!))
    }
    const q = query.value.trim().toLowerCase()
    if (!q) return list
    return list.filter(
      (c) =>
        (c.title ?? '').toLowerCase().includes(q) ||
        c.ref.toLowerCase().includes(q) ||
        plans
          .plansFor(c.ref)
          .some((p) => (convBase(p.path) ?? '').toLowerCase().includes(q))
    )
  })

  function planStatus(c: ConvEntry): PlanStatus {
    const ps = plans.plansFor(c.ref)
    if (!ps.length) return 'none'
    const n = ps.filter((p) => p.dispatch).length
    return n === ps.length ? 'all' : n ? 'some' : 'none'
  }

  /** Sections for the template: one flat pseudo-section when no group
   * toggle is on, project buckets (a multi-project conversation repeats
   * under each) or the three dispatch-state buckets. */
  const sections = computed<ConvSection[]>(() => {
    if (settings.convGroupProjects) {
      const buckets = new Map<string, ConvEntry[]>()
      for (const c of filtered.value) {
        for (const p of c.projects?.length ? c.projects : [null]) {
          const key = p ?? ''
          const bucket = buckets.get(key)
          if (bucket) bucket.push(c)
          else buckets.set(key, [c])
        }
      }
      return [...buckets]
        .map(([key, items]) => ({
          key: key || '__none__',
          label: key || 'No project',
          tip: key
            ? `Conversations filed under ${key}`
            : 'Conversations with no project filing',
          project: key || null,
          items,
        }))
        .sort((a, b) =>
          !a.project
            ? 1
            : !b.project
              ? -1
              : a.project.localeCompare(b.project)
        )
    }
    if (!settings.convGroupPlans) {
      return [
        {
          key: 'flat',
          label: null,
          tip: null,
          project: null,
          items: filtered.value,
        },
      ]
    }
    const buckets: Record<PlanStatus, ConvEntry[]> = {
      all: [],
      some: [],
      none: [],
    }
    for (const c of filtered.value) buckets[planStatus(c)].push(c)
    return CONV_GROUP_DEFS.map((d) => ({
      ...d,
      project: null,
      items: buckets[d.key],
    }))
      .filter((s) => s.items.length)
      .sort((a, b) => cmp(a.items[0], b.items[0]))
  })

  function toggleSearch() {
    searchOpen.value = !searchOpen.value
    if (!searchOpen.value) query.value = ''
  }

  const renaming = ref<string | null>(null)
  const renameText = ref('')
  const confirmingDelete = ref<string | null>(null)
  const confirmingPlan = ref<string | null>(null)
  /** Conversation refs whose plan-drafts branch is expanded. */
  const expanded = reactive(new Set<string>())

  /** The current conversation opens expanded — its plan branch is the
   * one the user most likely wants. Re-arms whenever the current one
   * changes (select, delete, server-side switch); rows the user
   * collapsed only stay collapsed until then. */
  watch(
    () => convs.activeRef,
    (r) => {
      if (r) expanded.add(r)
    },
    { immediate: true }
  )

  const menu = ref<{ x: number; y: number; items: MenuItem[] } | null>(null)

  /** On desktop the drawer stays open on select — items can be hopped
   * without re-opening; on mobile it collapses to reveal the chat. */
  function closeOnMobile() {
    if (!isDesktop()) opts.close()
  }

  /** A deliberate conversation switch while an agent chat holds the
   * stage hands it back to the secretary; in drawer mode the column
   * stays open beside the stage. */
  function revealStage() {
    if (settings.agentChatStage) agentChats.activateSecretary()
  }

  async function open(c: ConvEntry) {
    // Coupled: the global resume — the bus's conversation_changed
    // switches the chat (and every coupled client). Independent: a
    // local pin, nobody else moves. The tracked resume reports its
    // own outcome (pending toast + the row's status line).
    if (!(await convs.resume(c.ref))) return
    revealStage()
    closeOnMobile()
  }

  async function create() {
    if (!(await convs.create())) return
    revealStage()
    closeOnMobile()
  }

  /** "New conversation here" on a project section — filed under it
   * from the first meta record. */
  async function createHere(project: string) {
    if (!(await convs.create(undefined, [project]))) return
    revealStage()
    closeOnMobile()
  }

  async function saveOrganize(fields: {
    projects: string[]
    tags: string[]
  }) {
    const target = organizeFor.value
    organizeFor.value = null
    if (target) await convs.organize(target.conv.ref, fields)
  }

  function startRename(c: ConvEntry) {
    renaming.value = c.ref
    renameText.value = c.title ?? ''
  }

  async function commitRename() {
    if (!renaming.value) return
    // The tracked rename reports its own outcome.
    await convs.rename(renaming.value, renameText.value.trim())
    renaming.value = null
  }

  function cancelRename() {
    renaming.value = null
  }

  /** Two-step delete: first click arms (icon turns red, `?` badge),
   * second removes the conversation — pending plan drafts move to Archive General,
   * realized plans and their agent sessions are purged. Never
   * window.confirm — sandboxed iframes block it. Deleting the current
   * conversation lands on the next most recent one (or a new untitled
   * one) — the server switches before deleting. Busy rows (turn running
   * / queued prompts) get a disabled icon: the server refuses those. */
  async function removeConv(c: ConvEntry) {
    if (confirmingDelete.value !== c.ref) {
      confirmingDelete.value = c.ref
      return
    }
    confirmingDelete.value = null
    // The tracked remove reports its own outcome and holds the row
    // briefly so the green result is readable before it exits.
    await convs.remove(c.ref)
  }

  /** One click (no confirm — it's reversible): the refresh moves the
   * row to the other view after the result flick. */
  async function archiveConv(c: ConvEntry) {
    await convs.archive(c.ref, convs.view !== 'archived')
  }

  function ctx(ev: MouseEvent, c: ConvEntry) {
    const items: MenuItem[] = [
      { label: 'Resume', action: () => open(c) },
      { label: 'Rename', action: () => startRename(c) },
      {
        label: convs.view === 'archived' ? 'Unarchive' : 'Archive',
        action: () => archiveConv(c),
      },
      {
        label: 'Organize…',
        action: () =>
          (organizeFor.value = { x: ev.clientX, y: ev.clientY, conv: c }),
      },
    ]
    if (!busy(c) && !queuedCount(c)) {
      items.push({
        label: 'Delete',
        danger: true,
        action: () => {
          confirmingDelete.value = c.ref
        },
      })
    }
    menu.value = { x: ev.clientX, y: ev.clientY, items }
  }

  /** A turn is running there (live bookkeeping, else the listing). */
  function busy(c: ConvEntry): boolean {
    return convs.isBusy(c.ref) || Boolean(c.busy)
  }

  /** Prompts waiting in its queue. */
  function queuedCount(c: ConvEntry): number {
    return convs.queuedFor(c.ref).length || c.queued || 0
  }

  function togglePlans(ref: string) {
    if (expanded.has(ref)) expanded.delete(ref)
    else expanded.add(ref)
  }

  /** Row click: another conversation becomes current (its plan branch
   * expands with it, matching the default); clicking the current one
   * toggles its chevron instead of re-resuming it. */
  function rowClick(c: ConvEntry) {
    if (c.ref === convs.activeRef) {
      togglePlans(c.ref)
      return
    }
    expanded.add(c.ref)
    void open(c)
  }

  function openAgentChat(p: PlanInfo) {
    const d = p.dispatch
    if (!d?.blue_id) return
    const s = agents.items.find((x) => x.blue_id === d.blue_id)
    if (
      agentChats.toggleChat(
        s ?? {
          blue_id: d.blue_id,
          agent: d.agent,
          plan_path: p.path,
          title: convBase(p.path),
        }
      )
    ) {
      closeOnMobile()
    }
  }

  /** Two-step delete like the global list's: first click arms, second
   * removes the draft file. */
  async function removePlan(p: PlanInfo) {
    if (confirmingPlan.value !== p.path) {
      confirmingPlan.value = p.path
      return
    }
    confirmingPlan.value = null
    // The tracked remove reports its own outcome.
    await plans.remove(p.name)
  }

  return {
    searchOpen,
    query,
    projectFilter,
    tagFilter,
    organizeFor,
    sortOptions: convSortOptions,
    groupToggles,
    sortDirection,
    filtered,
    sections,
    toggleSearch,
    renaming,
    renameText,
    confirmingDelete,
    confirmingPlan,
    expanded,
    menu,
    open,
    create,
    createHere,
    saveOrganize,
    startRename,
    commitRename,
    cancelRename,
    removeConv,
    archiveConv,
    ctx,
    busy,
    queuedCount,
    togglePlans,
    rowClick,
    openAgentChat,
    removePlan,
  }
}
