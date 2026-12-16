<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import {
  ArrowDown,
  ArrowUp,
  CheckCheck,
  GitMerge,
  ListFilter,
  LoaderCircle,
  Play,
  RefreshCw,
  Search,
  SquareTerminal,
  Trash2,
} from 'lucide-vue-next'
import DrawerShell from '../ui/DrawerShell.vue'
import IconButton from '../ui/IconButton.vue'
import OpStatusLine from '../ui/OpStatusLine.vue'
import { isDesktop } from '../../composables/useViewport'
import { formatDateTime } from '../../utils/format'
import PlanRow from './PlanRow.vue'
import PlanStatusMarker from '../ui/PlanStatusMarker.vue'
import SearchRow from '../ui/SearchRow.vue'
import SortMenu, { type SortToggle } from '../ui/SortMenu.vue'
import { useAgentChatsStore } from '../../stores/agentChats'
import { useAgentsStore } from '../../stores/agents'
import { planDisplayName, usePlansStore } from '../../stores/plans'
import {
  laneOpKey,
  mergeableEntry,
  pendingPosition,
  queueOpKey,
  usePlanQueuesStore,
} from '../../stores/planQueues'
import { useSettingsStore } from '../../stores/settings'
import { useUiStore } from '../../stores/ui'
import type { PlanInfo, PlanQueueEntry, PlanQueueLane } from '../../types'

const emit = defineEmits<{ close: [] }>()

const plans = usePlansStore()
const queues = usePlanQueuesStore()
const agents = useAgentsStore()
const agentChats = useAgentChatsStore()
const settings = useSettingsStore()
const ui = useUiStore()

const tab = ref<'drafts' | 'queues'>('drafts')

const confirmingDelete = ref<string | null>(null)
const searchOpen = ref(false)
const query = ref('')
/** Chip filter — click a row's project chip to narrow the list,
 * click the active pill to clear. */
const projectFilter = ref<string | null>(null)

const groupToggles = computed<SortToggle[]>(() => [
  {
    label: 'Group by project',
    tip: 'Section drafts by their associated project instead of by conversation',
    checked: settings.planGroupProjects,
    onToggle: () =>
      (settings.planGroupProjects = !settings.planGroupProjects),
  },
])

const sortOptions = [
  {
    value: 'modified',
    label: 'Modified',
    tip: 'Most recently edited drafts first',
  },
  {
    value: 'name',
    label: 'Name',
    tip: 'Alphabetical by file name',
  },
] as const

/** Drafts sorted and filtered — grouped by conversation (or by
 * associated project when the toggle is on); a group-label hit keeps
 * the group whole. */
const visibleGroups = computed(() => {
  const q = query.value.trim().toLowerCase()
  const pf = projectFilter.value
  const match = (p: PlanInfo) =>
    (base(p.path) ?? '').toLowerCase().includes(q) ||
    planDisplayName(p.path).toLowerCase().includes(q)
  const bySort = (a: PlanInfo, b: PlanInfo) =>
    settings.planSort === 'name'
      ? (base(a.path) ?? '').localeCompare(base(b.path) ?? '')
      : b.modified.localeCompare(a.modified)
  if (settings.planGroupProjects) {
    // Buckets by the draft's single association — named projects
    // alphabetical, "No project" last.
    const buckets = new Map<string, PlanInfo[]>()
    for (const g of plans.visible) {
      for (const p of g.plans) {
        if (pf && p.project !== pf) continue
        if (q && !match(p)) continue
        const key = p.project ?? ''
        const bucket = buckets.get(key)
        if (bucket) bucket.push(p)
        else buckets.set(key, [p])
      }
    }
    return [...buckets]
      .map(([key, list]) => ({
        key: `project:${key}`,
        label: key || 'No project',
        ref: null as string | null,
        current: false,
        plans: [...list].sort(bySort),
      }))
      .sort((a, b) =>
        !a.key.slice(8)
          ? 1
          : !b.key.slice(8)
            ? -1
            : a.label.localeCompare(b.label)
      )
  }
  return plans.visible
    .map((g) => {
      const groupHit = q && g.label.toLowerCase().includes(q)
      let list = g.plans
      if (pf) list = list.filter((p) => p.project === pf)
      if (q && !groupHit) list = list.filter(match)
      return { ...g, plans: [...list].sort(bySort) }
    })
    .filter((g) => (!q && !pf) || g.plans.length)
})

function toggleSearch() {
  searchOpen.value = !searchOpen.value
  if (!searchOpen.value) query.value = ''
}

onMounted(() => void queues.refresh())

watch(tab, (t) => {
  if (t === 'queues') void queues.refresh()
})

/** On desktop the drawer stays open — the chat stacks as a column
 * beside it; on mobile it collapses to reveal the chat. */
function closeOnMobile() {
  if (!isDesktop()) emit('close')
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
        title: base(p.path),
      }
    )
  ) {
    closeOnMobile()
  }
}

function base(p: string) {
  return p.split('/').pop()
}

/** Two-step delete: first click arms (icon turns red, `?` badge),
 * second removes the draft file. Never window.confirm — sandboxed
 * iframes block it. */
async function removePlan(p: PlanInfo) {
  if (confirmingDelete.value !== p.path) {
    confirmingDelete.value = p.path
    return
  }
  confirmingDelete.value = null
  await plans.remove(p.name)
}

const queuedTotal = computed(() =>
  queues.lanes.reduce((n, l) => n + l.pending, 0)
)

function laneOf(entry: PlanQueueEntry): PlanQueueLane | undefined {
  return queues.lanes.find(
    (l) => l.key === `${entry.project}:${entry.checkout}`
  )
}

function pendingIndex(entry: PlanQueueEntry): number {
  return pendingPosition(laneOf(entry), entry) - 1
}

function pendingCount(entry: PlanQueueEntry): number {
  return (
    laneOf(entry)?.entries.filter((e) => e.status === 'pending').length ??
    0
  )
}

async function removeEntry(e: PlanQueueEntry) {
  await queues.remove(e)
}

function openEntryChat(e: PlanQueueEntry) {
  if (!e.blue_id) return
  const s = agents.items.find((x) => x.blue_id === e.blue_id)
  if (
    agentChats.toggleChat(
      s ?? {
        blue_id: e.blue_id,
        agent: e.agent ?? 'devin',
        plan_path: e.plan_path,
        title: planDisplayName(e.plan_path),
      }
    )
  ) {
    closeOnMobile()
  }
}
</script>

<template>
  <DrawerShell
    :title="tab === 'drafts' ? 'Plan drafts' : 'Plan queues'"
    resize-key="plans"
    @close="emit('close')"
  >
    <template #actions>
      <SortMenu
        v-if="tab === 'drafts'"
        tip="Sort & group — ordering criterion inside each group, grouping toggles"
        :options="sortOptions"
        :current="settings.planSort"
        :toggles="groupToggles"
        @select="
          (v) => (settings.planSort = v as typeof settings.planSort)
        "
      />
      <IconButton
        v-if="tab === 'drafts'"
        tip="Search plan drafts — filter by file or group name"
        :active="searchOpen"
        @click="toggleSearch"
      >
        <Search class="h-4 w-4" />
      </IconButton>
      <IconButton
        :tip="tab === 'drafts' ? 'Refresh plan list' : 'Refresh queues'"
        @click="tab === 'drafts' ? plans.refresh() : queues.refresh()"
      >
        <RefreshCw class="h-4 w-4" />
      </IconButton>
      <IconButton
        v-if="tab === 'drafts'"
        :tip="
          plans.showAll
            ? 'This conversation only - hides drafts from other sessions'
            : 'All conversations - shows every plan group on disk'
        "
        :class="plans.showAll ? 'bg-amber-500/20 text-amber-300' : ''"
        @click="plans.showAll = !plans.showAll"
      >
        <ListFilter class="h-4 w-4" />
      </IconButton>
    </template>
    <div
      class="flex items-center gap-1 border-b border-zinc-800 px-2 py-1.5"
    >
      <button
        class="rounded-md px-2 py-0.5 text-[11px] transition-colors"
        :class="
          tab === 'drafts'
            ? 'bg-zinc-700/60 text-zinc-200'
            : 'text-zinc-500 hover:text-zinc-300'
        "
        title="Plan drafts - files ready to dispatch"
        @click="tab = 'drafts'"
      >
        Drafts
      </button>
      <button
        class="flex items-center gap-1 rounded-md px-2 py-0.5 text-[11px] transition-colors"
        :class="
          tab === 'queues'
            ? 'bg-zinc-700/60 text-zinc-200'
            : 'text-zinc-500 hover:text-zinc-300'
        "
        title="Plan queues - chained plans running in series per checkout"
        @click="tab = 'queues'"
      >
        Queues
        <span
          v-if="queuedTotal"
          class="rounded-full bg-amber-500/20 px-1.5 text-[10px] text-amber-300"
          >{{ queuedTotal }}</span
        >
      </button>
    </div>
    <SearchRow
      v-if="tab === 'drafts' && searchOpen"
      v-model="query"
      placeholder="Filter by plan or group name…"
      @close="toggleSearch"
    />
    <div
      v-if="tab === 'drafts' && projectFilter"
      class="flex items-center gap-1.5 border-b border-zinc-800 px-3 py-1.5 text-[10px] text-zinc-500"
    >
      <span class="uppercase tracking-wider">Filter</span>
      <button
        class="rounded-full bg-amber-400/15 px-1.5 py-px text-amber-300 hover:bg-amber-400/25"
        title="Clear the project filter"
        @click="projectFilter = null"
      >
        {{ projectFilter }} ×
      </button>
    </div>
    <ul v-if="tab === 'drafts'">
      <template v-for="g in visibleGroups" :key="g.key">
        <li
          v-if="plans.showAll || settings.planGroupProjects"
          class="border-b border-zinc-800 bg-zinc-800/50 px-3 py-1.5 text-[10px] font-medium uppercase tracking-wider text-zinc-400"
        >
          {{ g.label }}
        </li>
        <PlanRow
          v-for="p in g.plans"
          :key="p.path"
          :plan="p"
          :armed="confirmingDelete === p.path"
          @open="plans.open(p)"
          @remove="removePlan(p)"
          @open-chat="openAgentChat(p)"
          @filter-project="(p) => (projectFilter = p)"
        />
      </template>
      <li
        v-if="!visibleGroups.some((g) => g.plans.length)"
        class="px-3 py-6 text-center text-xs text-zinc-600"
      >
        {{
          plans.visible.some((g) => g.plans.length)
            ? 'No drafts match the filter.'
            : 'No plan drafts.'
        }}
      </li>
    </ul>

    <ul v-else>
      <template v-for="lane in queues.lanes" :key="lane.key">
        <li
          class="flex items-center gap-2 border-b border-zinc-800 bg-zinc-800/50 px-3 py-1.5 text-[10px] font-medium uppercase tracking-wider text-zinc-400"
        >
          <span class="truncate">{{ lane.project }} · {{ lane.checkout }}</span>
          <span
            v-if="lane.pending"
            class="rounded-full bg-amber-500/20 px-1.5 normal-case text-amber-300"
            title="Queued plans waiting for this checkout"
            >{{ lane.pending }}</span
          >
          <OpStatusLine :op="ui.op(laneOpKey(lane.key))" />
          <span
            v-if="ui.op(laneOpKey(lane.key))?.phase === 'pending'"
            class="ml-auto shrink-0 p-1 text-amber-300"
            data-testid="op-spinner"
          >
            <LoaderCircle class="h-3.5 w-3.5 animate-spin" />
          </span>
          <IconButton
            v-else
            tip="Advance queue — commit the finished plan's work and dispatch the next queued plan"
            class="ml-auto shrink-0 text-zinc-500 hover:text-emerald-300 disabled:opacity-40"
            :disabled="queues.busy"
            @click="queues.advance(lane)"
          >
            <Play class="h-3.5 w-3.5" />
          </IconButton>
        </li>
        <li
          v-for="e in lane.entries"
          :key="e.id"
          class="border-b border-zinc-800/60 px-3 py-2"
          :class="e.status === 'done' || e.status === 'failed' ? 'opacity-60' : ''"
        >
          <div class="flex items-center gap-2">
            <PlanStatusMarker :entry="e" :lane="lane" />
            <span
              v-if="e.merged"
              class="shrink-0 text-emerald-400"
              title="Merged — this plan's commits are already on main"
            >
              <CheckCheck class="h-3 w-3" />
            </span>
            <span
              class="min-w-0 flex-1 truncate text-sm text-zinc-200"
              :title="e.plan_path"
              >{{ planDisplayName(e.plan_path) }}</span
            >
            <span
              v-if="ui.op(queueOpKey(e.id))?.phase === 'pending'"
              class="shrink-0 p-1 text-amber-300"
              :title="`${ui.op(queueOpKey(e.id))?.text} — the request is in flight`"
              data-testid="op-spinner"
            >
              <LoaderCircle class="h-3.5 w-3.5 animate-spin" />
            </span>
            <template v-else>
            <span
              v-if="e.status === 'pending' && pendingCount(e) > 1"
              class="flex shrink-0 items-center"
            >
              <IconButton
                tip="Move up — run earlier in the queue"
                class="text-zinc-500 hover:text-zinc-200 disabled:opacity-30"
                :disabled="pendingIndex(e) <= 0 || queues.busy"
                @click="queues.move(lane, e, -1)"
              >
                <ArrowUp class="h-3.5 w-3.5" />
              </IconButton>
              <IconButton
                tip="Move down — run later in the queue"
                class="text-zinc-500 hover:text-zinc-200 disabled:opacity-30"
                :disabled="
                  pendingIndex(e) < 0 ||
                  pendingIndex(e) >= pendingCount(e) - 1 ||
                  queues.busy
                "
                @click="queues.move(lane, e, 1)"
              >
                <ArrowDown class="h-3.5 w-3.5" />
              </IconButton>
            </span>
            <IconButton
              v-if="mergeableEntry(e)"
              :armed="queues.confirmingMerge === e.id"
              :tip="
                queues.confirmingMerge === e.id
                  ? 'Confirm merge — lands the last pushed head on main'
                  : e.phase === 'running'
                    ? 'Merge to main — merges the last pushed head (the worker is still running)'
                    : 'Merge to main — lands this plan’s pushed branch on the repo default'
              "
              class="shrink-0"
              :class="
                queues.confirmingMerge === e.id
                  ? 'text-red-300'
                  : 'text-zinc-500 hover:text-emerald-300'
              "
              :disabled="queues.busy"
              @click="queues.merge(e)"
            >
              <GitMerge class="h-3.5 w-3.5" />
            </IconButton>
            <IconButton
              v-if="e.blue_id"
              :active="agentChats.activeRef === e.blue_id"
              :tip="
                agentChats.activeRef === e.blue_id
                  ? 'Hide agent chat — returns to the secretary stage'
                  : agentChats.chats.some((c) => c.ref === e.blue_id)
                    ? 'Switch to this agent chat'
                    : 'Open agent chat — full history, messages, dictation'
              "
              class="shrink-0"
              :class="
                agentChats.activeRef === e.blue_id
                  ? ''
                  : 'text-zinc-500 hover:text-sky-300'
              "
              @click="openEntryChat(e)"
            >
              <SquareTerminal class="h-3.5 w-3.5" />
            </IconButton>
            <IconButton
              :armed="queues.confirming === e.id"
              :tip="
                queues.confirming === e.id
                  ? 'Confirm remove — drops this queue entry'
                  : 'Remove from queue'
              "
              class="shrink-0"
              :class="
                queues.confirming === e.id
                  ? 'text-red-300'
                  : 'text-zinc-500 hover:text-red-300'
              "
              @click="removeEntry(e)"
            >
              <Trash2 class="h-3.5 w-3.5" />
            </IconButton>
            </template>
          </div>
          <div class="mt-0.5 flex items-center gap-2 text-[10px] text-zinc-500">
            <OpStatusLine :op="ui.op(queueOpKey(e.id))" />
            <span v-if="e.branch" class="truncate">{{ e.branch }}</span>
            <span
              v-else-if="e.effective_branch_base || e.branch_base"
              class="truncate"
              >from {{ e.effective_branch_base || e.branch_base }}</span
            >
            <span v-else-if="e.branch_mode === 'chain'" class="truncate"
              >chained</span
            >
            <span v-if="e.enqueued_at" class="ml-auto shrink-0">{{
              formatDateTime(e.enqueued_at)
            }}</span>
          </div>
        </li>
      </template>
      <li
        v-if="!queues.lanes.length"
        class="px-3 py-6 text-center text-xs text-zinc-600"
      >
        No plan queues.
      </li>
    </ul>
  </DrawerShell>
</template>
