<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import {
  GitMerge,
  ListPlus,
  LoaderCircle,
  Play,
  SquareTerminal,
  Trash2,
} from 'lucide-vue-next'
import IconButton from '../ui/IconButton.vue'
import OpStatusLine from '../ui/OpStatusLine.vue'
import PlanStatusMarker from '../ui/PlanStatusMarker.vue'
import { formatDateTime } from '../../utils/format'
import { useAgentChatsStore } from '../../stores/agentChats'
import { usePlanQueuesStore } from '../../stores/planQueues'
import { usePlansStore } from '../../stores/plans'
import { useUiStore } from '../../stores/ui'
import { planOpKey } from '../../stores/plans'
import type { PlanInfo } from '../../types'

const props = defineProps<{ plan: PlanInfo; armed: boolean }>()
const emit = defineEmits<{
  open: []
  remove: []
  openChat: []
  filterProject: [project: string]
}>()

const agentChats = useAgentChatsStore()
const plans = usePlansStore()
const queues = usePlanQueuesStore()
const ui = useUiStore()

const nameEl = ref<HTMLElement | null>(null)
const tipStyle = ref<{ left: string; top: string } | null>(null)
let hoverTimer: ReturnType<typeof setTimeout> | null = null

/** Hover on the truncated name opens a floating card with the full
 * name, meta and a content peek — the native `title` can't hold a
 * multi-line preview. Teleported to body (the drawer's backdrop-blur
 * would re-root `fixed`), clamped to the viewport, and the body is
 * lazy-fetched once per plan into the store's `contents` map. */
function showTip() {
  const el = nameEl.value
  if (!el) return
  plans.peek(props.plan.name)
  const r = el.getBoundingClientRect()
  const W = 288
  const H = Math.min(260, window.innerHeight - 16)
  tipStyle.value = {
    left: `${Math.max(8, Math.min(r.left, window.innerWidth - W - 8))}px`,
    top: `${
      r.bottom + 6 + H > window.innerHeight
        ? Math.max(8, r.top - H - 6)
        : r.bottom + 6
    }px`,
  }
  window.addEventListener('scroll', hideTip, true)
}

function hideTip() {
  tipStyle.value = null
  window.removeEventListener('scroll', hideTip, true)
}

function onNameEnter() {
  hoverTimer = setTimeout(showTip, 250)
}

function onNameLeave() {
  if (hoverTimer) clearTimeout(hoverTimer)
  hoverTimer = null
  hideTip()
}

onBeforeUnmount(() => {
  if (hoverTimer) clearTimeout(hoverTimer)
  window.removeEventListener('scroll', hideTip, true)
})

/** First ~8 lines of the draft, hard-capped — enough to tell what
 * the plan is about without opening it. */
const snippet = computed(() => {
  const c = plans.contents.get(props.plan.name)
  if (!c) return ''
  const head = c.split('\n').slice(0, 8).join('\n').trim()
  return head.length > 450 ? `${head.slice(0, 450).trimEnd()}…` : head
})

/** The row's session is the chat on stage — its console button then
 * hides the chat (back to the secretary stage) instead of jumping. */
const chatActive = computed(
  () => agentChats.activeRef === props.plan.dispatch?.blue_id
)
const chatTip = computed(() =>
  chatActive.value
    ? 'Hide agent chat — returns to the secretary stage'
    : agentChats.chats.some((c) => c.ref === props.plan.dispatch?.blue_id)
      ? 'Switch to this agent chat'
      : 'Open agent chat — full history, messages, dictation'
)

/** The draft's newest queue entry — a pending one marks the row
 * queued even while a stale terminal dispatch dot would still show. */
const queueStatus = computed(() => queues.entryForPlan(props.plan))

const dispatchLine = computed(() => {
  const d = props.plan.dispatch
  if (!d) return ''
  return `${d.agent} ${d.blue_id} — ${d.done ? d.state : 'running'}`
})

function base(p: string) {
  return p.split('/').pop()
}

/** The row's in-flight/settled op — the status line under the name. */
const op = computed(() => ui.op(planOpKey(props.plan.path)))

/** One-click enqueue onto the draft's associated project lane —
 * the server picks the checkout (main) and chains behind a live
 * head as usual. The tracked enqueue reports its own outcome. */
async function enqueuePlan() {
  const project = props.plan.project
  if (!project) return
  await queues.enqueueOnProject(props.plan.path, project)
}

/** Two-step dispatch — shares the store's armed slot with the
 * detail drawer (arming one disarms the other). The tracked
 * dispatch reports its own outcome. */
async function dispatchPlan() {
  const project = props.plan.project
  if (!project) return
  await plans.dispatch(props.plan.path, project)
}
</script>

<!-- One plan-draft row, shared by the global plans drawer and the
     per-conversation branch in the conversations drawer: dispatch
     dot, open-chat jump and the two-step delete all behave the same
     in both places. The parent owns the armed (confirm) state so
     arming one row disarms the others in its list. -->
<template>
  <li
    class="cursor-pointer border-b border-zinc-800/60 px-3 py-2 hover:bg-zinc-800/50"
    @click.stop="emit('open')"
  >
    <div class="flex items-center gap-2">
      <PlanStatusMarker
        :entry="queueStatus?.entry"
        :lane="queueStatus?.lane"
        :dispatch="plan.dispatch"
      />
      <span
        ref="nameEl"
        class="min-w-0 flex-1 truncate text-sm text-zinc-200"
        @mouseenter="onNameEnter"
        @mouseleave="onNameLeave"
        @click="hideTip"
        >{{ base(plan.path) }}</span
      >
      <span
        v-if="op?.phase === 'pending'"
        class="ml-auto shrink-0 p-1.5 text-amber-300"
        :title="`${op.text} — the request is in flight`"
        data-testid="op-spinner"
      >
        <LoaderCircle class="h-3.5 w-3.5 animate-spin" />
      </span>
      <template v-else>
      <IconButton
        v-if="plan.dispatch?.blue_id"
        :active="chatActive"
        :tip="chatTip"
        class="ml-auto shrink-0"
        :class="chatActive ? '' : 'text-zinc-500 hover:text-sky-300'"
        @click.stop="emit('openChat')"
      >
        <SquareTerminal class="h-3.5 w-3.5" />
      </IconButton>
      <IconButton
        v-if="plan.project"
        :tip="`Enqueue on ${plan.project} — chains behind the lane's head (or dispatches at once when idle)`"
        class="ml-auto shrink-0 text-zinc-500 hover:text-amber-300"
        :disabled="queues.busy"
        @click.stop="enqueuePlan"
      >
        <ListPlus class="h-3.5 w-3.5" />
      </IconButton>
      <IconButton
        v-if="plan.project"
        :armed="plans.confirming === plan.path"
        :tip="
          plans.confirming === plan.path
            ? 'Confirm dispatch — click again to run it'
            : `Dispatch now on ${plan.project} — one click to arm, a second to run`
        "
        class="shrink-0"
        :class="
          plans.confirming === plan.path
            ? 'text-red-300'
            : 'text-zinc-500 hover:text-emerald-300'
        "
        @click.stop="dispatchPlan"
      >
        <Play class="h-3.5 w-3.5" />
      </IconButton>
      <IconButton
        v-if="queues.mergeablePlan(plan)"
        :armed="queues.confirmingMerge === plan.path"
        :tip="
          queues.confirmingMerge === plan.path
            ? 'Confirm merge — click again to run it'
            : 'Merge to main — lands this plan’s pushed branch on the repo default'
        "
        class="shrink-0"
        :class="
          queues.confirmingMerge === plan.path
            ? 'text-red-300'
            : 'text-zinc-500 hover:text-emerald-300'
        "
        :disabled="queues.busy"
        @click.stop="queues.mergePlan(plan)"
      >
        <GitMerge class="h-3.5 w-3.5" />
      </IconButton>
      <IconButton
        :armed="armed"
        :tip="
          armed
            ? plan.dispatch?.blue_id
              ? 'Confirm delete — removes the .md file and purges its agent session'
              : 'Confirm delete — removes the .md file'
            : 'Delete plan draft'
        "
        class="shrink-0"
        :class="
          armed
            ? 'text-red-300'
            : 'text-zinc-500 hover:text-red-300'
        "
        @click.stop="emit('remove')"
      >
        <Trash2 class="h-3.5 w-3.5" />
      </IconButton>
      </template>
    </div>
    <div class="mt-0.5 flex items-center gap-1.5 text-[10px] text-zinc-500">
      <OpStatusLine :op="op" />
      <span>{{ formatDateTime(plan.modified) }}</span>
      <button
        v-if="plan.project"
        class="rounded-full bg-amber-400/10 px-1.5 py-px text-amber-300 hover:bg-amber-400/20"
        :title="`Project ${plan.project} — click to filter plans by it`"
        @click.stop="emit('filterProject', plan.project)"
      >
        {{ plan.project }}
      </button>
    </div>
  </li>
  <Teleport to="body">
    <div
      v-if="tipStyle"
      class="pointer-events-none fixed z-50 w-72 rounded-md border border-zinc-700 bg-zinc-900 p-2.5 shadow-xl"
      :style="tipStyle"
      data-testid="plan-hover-tip"
    >
      <div class="break-all text-xs font-medium text-zinc-100">
        {{ base(plan.path) }}
      </div>
      <div
        class="mt-1 flex flex-wrap items-center gap-x-1.5 text-[10px] text-zinc-500"
      >
        <span>{{ formatDateTime(plan.modified) }}</span>
        <span v-if="dispatchLine" class="text-zinc-400"
          >· {{ dispatchLine }}</span
        >
      </div>
      <div
        v-if="snippet"
        class="mt-1.5 max-h-44 overflow-hidden whitespace-pre-wrap break-words rounded bg-zinc-950/60 p-1.5 font-mono text-[10px] leading-relaxed text-zinc-400"
      >
        {{ snippet }}
      </div>
      <div v-else class="mt-1.5 text-[10px] italic text-zinc-600">
        Loading preview…
      </div>
    </div>
  </Teleport>
</template>
