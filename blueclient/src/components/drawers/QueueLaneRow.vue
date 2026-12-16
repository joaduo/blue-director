<script setup lang="ts">
import { computed } from 'vue'
import {
  ChevronDown,
  ChevronRight,
  Eraser,
  ListOrdered,
  LoaderCircle,
  Play,
} from 'lucide-vue-next'
import IconButton from '../ui/IconButton.vue'
import OpStatusLine from '../ui/OpStatusLine.vue'
import type { ProjectTreeRow } from '../../composables/useProjectRows'
import { laneOpKey, usePlanQueuesStore } from '../../stores/planQueues'
import { useProjectTreeStore } from '../../stores/projectTree'
import { useUiStore } from '../../stores/ui'

const props = defineProps<{ r: ProjectTreeRow }>()

const tree = useProjectTreeStore()
const queues = usePlanQueuesStore()
const ui = useUiStore()

/** In-flight/settled lane op (advance/drain) — amber → green/red. */
const op = computed(() =>
  props.r.lane ? ui.op(laneOpKey(props.r.lane.key)) : undefined
)
</script>

<!-- Queue level — skipped when the lane holds one plan. -->
<template>
  <li
    v-if="r.lane"
    class="flex items-center gap-2 border-b border-zinc-800/60 bg-zinc-800/40 py-1.5 pr-3"
    :style="{ paddingLeft: `${12 + r.depth * 14}px` }"
  >
    <IconButton
      :tip="tree.isCollapsed(r.key) ? 'Expand' : 'Collapse'"
      class="shrink-0 text-zinc-500"
      @click="tree.toggle(r.key)"
    >
      <ChevronDown v-if="!tree.isCollapsed(r.key)" class="h-3.5 w-3.5" />
      <ChevronRight v-else class="h-3.5 w-3.5" />
    </IconButton>
    <ListOrdered class="h-3.5 w-3.5 shrink-0 text-zinc-400" />
    <span class="text-[10px] font-medium uppercase tracking-wider text-zinc-500"
      >plan queue</span
    >
    <span
      v-if="r.lane.pending"
      class="rounded-full bg-amber-500/20 px-1.5 text-amber-300"
      title="Queued plans waiting for this checkout"
      >{{ r.lane.pending }}</span
    >
    <OpStatusLine :op="op" />
    <span class="ml-auto flex shrink-0 items-center">
      <span
        v-if="op?.phase === 'pending'"
        class="p-1.5 text-amber-300"
        :title="`${op.text} — the request is in flight`"
        data-testid="op-spinner"
      >
        <LoaderCircle class="h-3.5 w-3.5 animate-spin" />
      </span>
      <template v-else>
      <IconButton
        v-if="r.lane.entries.some((e) => e.status === 'done')"
        :armed="queues.confirmingDrain === r.lane.key"
        :tip="
          queues.confirmingDrain === r.lane.key
            ? 'Confirm drain — drops the finished entries from this queue'
            : 'Drain queue — drops finished (done) entries; queued, running and failed plans stay'
        "
        :class="
          queues.confirmingDrain === r.lane.key
            ? 'text-red-300'
            : 'text-zinc-500 hover:text-amber-300'
        "
        :disabled="queues.busy"
        @click="queues.drain(r.lane)"
      >
        <Eraser class="h-3.5 w-3.5" />
      </IconButton>
      <IconButton
        tip="Advance queue — commit the finished plan's work and dispatch the next queued plan"
        class="text-zinc-500 hover:text-emerald-300 disabled:opacity-40"
        :disabled="queues.busy"
        @click="queues.advance(r.lane)"
      >
        <Play class="h-3.5 w-3.5" />
      </IconButton>
      </template>
    </span>
  </li>
</template>
