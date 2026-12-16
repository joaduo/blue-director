<script setup lang="ts">
import { ChevronDown, ChevronRight, GitBranch } from 'lucide-vue-next'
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

<!-- Worktree level — only rendered when the project has several
     checkouts. -->
<template>
  <li
    v-if="r.c"
    class="border-b border-zinc-800/60 px-3 py-1.5"
    :style="{ paddingLeft: `${12 + r.depth * 14}px` }"
  >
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
      <GitBranch
        class="h-3.5 w-3.5 shrink-0"
        :class="r.c.worktree ? 'text-sky-400' : 'text-zinc-400'"
      />
      <span
        class="min-w-0 flex-1 truncate text-sm text-zinc-200"
        :title="`${r.c.path}${r.c.worktree ? ' — linked worktree' : ' — main checkout'}`"
        >{{ r.c.name }}</span
      >
      <span
        v-if="r.c.busy"
        class="h-1.5 w-1.5 shrink-0 animate-pulse rounded-full bg-amber-400"
        title="an agent is working here"
      />
    </div>
    <ProbePendingLine v-if="probePending(r.p, r.c)" />
    <CheckoutStateLine
      v-else
      :p="r.p"
      :c="r.c"
      @open-agent="emit('openAgent')"
    />
  </li>
</template>
