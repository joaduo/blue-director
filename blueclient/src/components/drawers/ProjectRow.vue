<script setup lang="ts">
import {
  ChevronDown,
  ChevronRight,
  Folder,
  TriangleAlert,
} from 'lucide-vue-next'
import IconButton from '../ui/IconButton.vue'
import CheckoutStateLine from './CheckoutStateLine.vue'
import ProbePendingLine from './ProbePendingLine.vue'
import {
  probePending,
  rowHasChildren,
  type ProjectTreeRow,
} from '../../composables/useProjectRows'
import { useProjectTreeStore } from '../../stores/projectTree'

defineProps<{ r: ProjectTreeRow }>()

const emit = defineEmits<{ openAgent: [] }>()

const tree = useProjectTreeStore()
</script>

<!-- Project level — a single-checkout project folds the worktree
     level's state line into its own row. -->
<template>
  <li class="border-b border-zinc-800/60 px-3 py-2">
    <div class="flex items-center gap-1.5">
      <IconButton
        v-if="rowHasChildren(r)"
        :tip="tree.isCollapsed(r.key) ? 'Expand' : 'Collapse'"
        class="shrink-0 text-zinc-500"
        @click="tree.toggle(r.key)"
      >
        <ChevronDown v-if="!tree.isCollapsed(r.key)" class="h-3.5 w-3.5" />
        <ChevronRight v-else class="h-3.5 w-3.5" />
      </IconButton>
      <span v-else class="w-[26px] shrink-0" />
      <Folder class="h-3.5 w-3.5 shrink-0 text-zinc-400" />
      <span
        class="min-w-0 flex-1 truncate text-sm font-medium text-zinc-100"
        :title="r.p.path"
        >{{ r.p.name }}</span
      >
      <TriangleAlert
        v-if="r.p.probe_error"
        class="h-3 w-3 shrink-0 text-red-400"
        :title="`Live probe failed — ${r.p.probe_error}`"
      />
      <span
        v-if="r.p.agent_user"
        class="shrink-0 rounded bg-zinc-800/80 px-1 text-[9px] uppercase tracking-wide text-zinc-400"
        :title="`Agent user — sessions run as ${r.p.agent_user}`"
        >{{ r.p.agent_user }}</span
      >
    </div>
    <ProbePendingLine
      v-if="(r.c && probePending(r.p, r.c)) || (!r.p.checkouts.length && probePending(r.p))"
    />
    <CheckoutStateLine
      v-else-if="r.c"
      :p="r.p"
      :c="r.c"
      @open-agent="emit('openAgent')"
    />
  </li>
</template>
