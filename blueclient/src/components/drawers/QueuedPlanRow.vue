<script setup lang="ts">
import { computed } from 'vue'
import {
  CheckCheck,
  FileText,
  GitMerge,
  LoaderCircle,
  SquareTerminal,
} from 'lucide-vue-next'
import IconButton from '../ui/IconButton.vue'
import OpStatusLine from '../ui/OpStatusLine.vue'
import PlanStatusMarker from '../ui/PlanStatusMarker.vue'
import {
  sessionOf,
  type ProjectTreeRow,
} from '../../composables/useProjectRows'
import { useAgentChatsStore } from '../../stores/agentChats'
import {
  mergeableEntry,
  queueOpKey,
  usePlanQueuesStore,
} from '../../stores/planQueues'
import { planDisplayName } from '../../stores/plans'
import { useUiStore } from '../../stores/ui'

const props = defineProps<{ r: ProjectTreeRow }>()

const emit = defineEmits<{
  open: []
  openAgent: []
}>()

const agentChats = useAgentChatsStore()
const queues = usePlanQueuesStore()
const ui = useUiStore()

/** In-flight/settled op on this queue entry — amber → green/red. */
const op = computed(() =>
  props.r.e ? ui.op(queueOpKey(props.r.e.id)) : undefined
)
</script>

<!-- A plan entry in a checkout's queue lane — also the folded form
     for a single-entry lane. -->
<template>
  <li
    v-if="r.e"
    class="flex cursor-pointer items-center gap-2 border-b border-zinc-800/60 py-1.5 pr-3 hover:bg-zinc-800/40"
    :style="{ paddingLeft: `${12 + r.depth * 14 + 26}px` }"
    @click="emit('open')"
  >
    <PlanStatusMarker :entry="r.e" :lane="r.lane" />
    <span
      v-if="r.e.merged"
      class="shrink-0 text-emerald-400"
      title="Merged — this plan's commits are already on main"
    >
      <CheckCheck class="h-3 w-3" />
    </span>
    <FileText class="h-3.5 w-3.5 shrink-0 text-zinc-500" />
    <span
      class="min-w-0 flex-1 truncate text-sm text-zinc-200"
      :title="r.e.plan_path"
      >{{ planDisplayName(r.e.plan_path) }}</span
    >
    <OpStatusLine :op="op" />
    <span
      v-if="op?.phase === 'pending'"
      class="shrink-0 p-1.5 text-amber-300"
      :title="`${op.text} — the request is in flight`"
      data-testid="op-spinner"
    >
      <LoaderCircle class="h-3.5 w-3.5 animate-spin" />
    </span>
    <IconButton
      v-else-if="mergeableEntry(r.e)"
      :armed="queues.confirmingMerge === r.e.id"
      :tip="
        queues.confirmingMerge === r.e.id
          ? 'Confirm merge — lands the last pushed head on main'
          : sessionOf(r.c, r.e)?.state === 'running'
            ? 'Merge to main — merges the last pushed head (the worker is still running)'
            : 'Merge to main — lands this plan’s pushed branch on the repo default'
      "
      class="shrink-0"
      :class="
        queues.confirmingMerge === r.e.id
          ? 'text-red-300'
          : 'text-zinc-500 hover:text-emerald-300'
      "
      :disabled="queues.busy"
      @click.stop="queues.merge(r.e)"
    >
      <GitMerge class="h-3.5 w-3.5" />
    </IconButton>
    <IconButton
      v-if="r.e.blue_id"
      :active="agentChats.activeRef === r.e.blue_id"
      :tip="
        agentChats.activeRef === r.e.blue_id
          ? 'Hide agent chat — returns to the secretary stage'
          : agentChats.chats.some((c) => c.ref === r.e?.blue_id)
            ? 'Switch to this agent chat'
            : sessionOf(r.c, r.e)
              ? `Agent ${r.e.blue_id} is ${sessionOf(r.c, r.e)?.state} — open chat`
              : 'Open agent chat — full history, messages, dictation'
      "
      class="shrink-0 text-zinc-500 hover:text-sky-300"
      @click.stop="emit('openAgent')"
    >
      <SquareTerminal class="h-3.5 w-3.5" />
    </IconButton>
  </li>
</template>
