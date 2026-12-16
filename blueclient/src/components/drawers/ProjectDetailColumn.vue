<script setup lang="ts">
import { computed, defineAsyncComponent, ref, watch } from 'vue'
import {
  ArrowLeft,
  BookOpen,
  FileCode,
  GitMerge,
  LoaderCircle,
  SquareTerminal,
} from 'lucide-vue-next'
import DrawerShell from '../ui/DrawerShell.vue'
import IconButton from '../ui/IconButton.vue'
import OpStatusLine from '../ui/OpStatusLine.vue'
import PlanStatusMarker from '../ui/PlanStatusMarker.vue'
// marked + highlight.js + DOMPurify load on first plan open, not boot.
const MarkdownView = defineAsyncComponent(
  () => import('../markdown/MarkdownView.vue')
)
const MarkdownSourceView = defineAsyncComponent(
  () => import('../markdown/MarkdownSourceView.vue')
)
import { formatDateTime } from '../../utils/format'
import { useAgentChatsStore } from '../../stores/agentChats'
import { planDisplayName } from '../../stores/plans'
import {
  mergeableEntry,
  queueOpKey,
  usePlanQueuesStore,
} from '../../stores/planQueues'
import { useProjectTreeStore } from '../../stores/projectTree'
import { useUiStore } from '../../stores/ui'

/** Opening the entry's agent chat collapses the whole drawer stack on
 * mobile — the parent decides via its own close emit. */
const emit = defineEmits<{ close: [] }>()

const tree = useProjectTreeStore()
const queues = usePlanQueuesStore()
const agentChats = useAgentChatsStore()
const ui = useUiStore()

const detail = computed(() => tree.detail)

/** In-flight/settled op on the displayed entry — amber → green/red. */
const entryOp = computed(() =>
  detail.value ? ui.op(queueOpKey(detail.value.entry.id)) : undefined
)
/** The lane the detail column's entry belongs to — feeds the shared
 * status marker's queued tooltip. */
const detailLane = computed(() =>
  queues.lanes.find((l) => l.key === detail.value?.key)
)

/** Rendered vs. raw markdown in the detail column — resets each time
 * a different entry opens, same default as the plan preview. */
const detailView = ref<'rendered' | 'raw'>('rendered')
watch(
  () => detail.value?.entry.id,
  () => (detailView.value = 'rendered')
)

function toggleDetailView() {
  detailView.value = detailView.value === 'rendered' ? 'raw' : 'rendered'
}

/** The detail column's console button — same toggle contract as the
 * tree rows. */
function openDetailAgent() {
  const e = detail.value?.entry
  if (!e?.blue_id) return
  if (
    agentChats.toggleChat({
      blue_id: e.blue_id,
      agent: e.agent,
      plan_path: e.plan_path,
      project: e.project,
    })
  ) {
    emit('close')
  }
}
</script>

<!-- plan detail column — to the right of the list, same contract
     as the conversation plan preview -->
<template>
  <DrawerShell
    v-if="detail || tree.detailLoading"
    resize-key="queuePlanDetail"
    @close="tree.closeDetail()"
  >
    <template #title>
      <IconButton
        tip="Back to the tree — the drawer stays open"
        @click="tree.closeDetail()"
      >
        <ArrowLeft class="h-4 w-4" />
      </IconButton>
      <span
        class="truncate text-xs text-zinc-300"
        :title="detail?.entry.plan_path"
        >{{
          detail ? planDisplayName(detail.entry.plan_path) : 'Plan'
        }}</span
      >
    </template>
    <div v-if="tree.detailLoading" class="px-3 py-6 text-xs text-zinc-600">
      Loading plan…
    </div>
    <div v-else-if="detail" class="flex h-full flex-col">
      <div class="px-3 py-2">
        <div class="flex items-center gap-2">
          <PlanStatusMarker :entry="detail.entry" :lane="detailLane" />
          <span class="text-xs text-zinc-400"
            >{{ detail.entry.status
            }}{{ detail.entry.merged ? ' · merged to main' : '' }} ·
            {{ detail.key }}</span
          >
          <span class="ml-auto flex shrink-0 items-center">
            <IconButton
              v-if="detail.entry.blue_id"
              :active="agentChats.activeRef === detail.entry.blue_id"
              :tip="
                agentChats.activeRef === detail.entry.blue_id
                  ? 'Hide agent chat — returns to the secretary stage'
                  : agentChats.chats.some(
                        (c) => c.ref === detail!.entry.blue_id
                      )
                    ? 'Switch to this agent chat'
                    : 'Open the agent session for this plan'
              "
              class="text-zinc-500 hover:text-sky-300"
              @click="openDetailAgent()"
            >
              <SquareTerminal class="h-3.5 w-3.5" />
            </IconButton>
            <span
              v-if="entryOp?.phase === 'pending'"
              class="p-1.5 text-amber-300"
              :title="`${entryOp.text} — the request is in flight`"
              data-testid="op-spinner"
            >
              <LoaderCircle class="h-3.5 w-3.5 animate-spin" />
            </span>
            <IconButton
              v-else-if="mergeableEntry(detail.entry)"
              :armed="queues.confirmingMerge === detail.entry.id"
              :tip="
                queues.confirmingMerge === detail.entry.id
                  ? 'Confirm merge — lands the last pushed head on main'
                  : 'Merge to main — lands this plan’s pushed branch on the repo default'
              "
              class="shrink-0"
              :class="
                queues.confirmingMerge === detail.entry.id
                  ? 'text-red-300'
                  : 'text-zinc-500 hover:text-emerald-300'
              "
              :disabled="queues.busy"
              @click="queues.merge(detail.entry)"
            >
              <GitMerge class="h-3.5 w-3.5" />
            </IconButton>
            <IconButton
              v-if="detail.plan?.content"
              :tip="
                detailView === 'rendered'
                  ? 'Show source - Syntax-highlighted raw markdown'
                  : 'Show rendered - Formatted markdown view'
              "
              class="text-zinc-500 hover:text-sky-300"
              @click="toggleDetailView"
            >
              <FileCode v-if="detailView === 'rendered'" class="h-3.5 w-3.5" />
              <BookOpen v-else class="h-3.5 w-3.5" />
            </IconButton>
          </span>
        </div>
        <div class="mt-2 space-y-1 text-[11px] text-zinc-500">
          <OpStatusLine :op="entryOp" />
          <div v-if="detail.entry.branch">
            branch <span class="font-mono text-zinc-300">{{ detail.entry.branch }}</span>
          </div>
          <div v-if="detail.entry.result">
            result — {{ detail.entry.result }}
          </div>
          <div v-if="detail.entry.enqueued_at">
            queued {{ formatDateTime(detail.entry.enqueued_at) }}
          </div>
        </div>
      </div>
      <div class="min-h-0 flex-1 overflow-y-auto">
        <template v-if="detail.plan?.content">
          <MarkdownView
            v-if="detailView === 'rendered'"
            :source="detail.plan.content"
          />
          <MarkdownSourceView v-else :source="detail.plan.content" />
        </template>
        <div v-else class="mt-3 px-3 text-[11px] italic text-zinc-600">
          Plan file no longer exists.
        </div>
      </div>
    </div>
  </DrawerShell>
</template>
