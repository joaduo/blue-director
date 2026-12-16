<script setup lang="ts">
import { LoaderCircle, SquareTerminal } from 'lucide-vue-next'
import CheckoutActionsMenu from '../ui/CheckoutActionsMenu.vue'
import IconButton from '../ui/IconButton.vue'
import OpStatusLine from '../ui/OpStatusLine.vue'
import {
  checkoutSession,
  claimLine,
  runningLabel,
  shortHead,
} from '../../composables/useProjectRows'
import { useAgentChatsStore } from '../../stores/agentChats'
import { checkoutOpKey } from '../../stores/projectTree'
import { useUiStore } from '../../stores/ui'
import type { ProjectCheckout, ProjectOverview } from '../../types'

defineProps<{
  p: ProjectOverview
  c: ProjectCheckout
}>()

const emit = defineEmits<{ openAgent: [] }>()

const agentChats = useAgentChatsStore()
const ui = useUiStore()
</script>

<!-- Live git state + agent console for a checkout — shared by the
     folded single-checkout project row and the worktree level. -->
<template>
  <div class="mt-0.5 flex items-center gap-1.5 pl-8 text-[10px] text-zinc-500">
    <span
      class="h-1.5 w-1.5 shrink-0 rounded-full"
      :class="
        !c.provisioned
          ? 'bg-zinc-600'
          : c.busy
            ? 'animate-pulse bg-amber-400'
            : c.dirty
              ? 'bg-amber-400'
              : 'bg-emerald-400'
      "
      :title="
        !c.provisioned
          ? 'not provisioned'
          : c.busy
            ? 'an agent is working here'
            : c.dirty
              ? `${c.files ?? 0} uncommitted file(s)`
              : 'clean'
      "
    />
    <span v-if="c.dirty" class="shrink-0 text-amber-400">dirty</span>
    <template v-if="c.provisioned">
      <span class="truncate font-mono">{{ c.branch || 'detached' }}</span>
      <span class="shrink-0 font-mono text-zinc-600">{{ shortHead(c) }}</span>
      <span
        v-if="runningLabel(p, c)"
        class="flex shrink-0 items-center gap-1 text-amber-300"
      >
        <LoaderCircle class="h-3 w-3 animate-spin" />
        {{ runningLabel(p, c) }}
      </span>
      <OpStatusLine v-else :op="ui.op(checkoutOpKey(p.name, c.name))" />
      <span class="truncate" :title="claimLine(c)"> · {{ claimLine(c) }}</span>
    </template>
    <span v-else class="truncate">{{
      c.probed === false ? 'live state unavailable' : 'not provisioned'
    }}</span>
    <span
      class="ml-auto flex shrink-0 items-center"
      :title="c.actions.enabled ? undefined : (c.actions.reason ?? undefined)"
    >
      <IconButton
        v-if="c.sessions.length"
        :active="agentChats.activeRef === checkoutSession(c)?.blue_id"
        :tip="
          agentChats.activeRef === checkoutSession(c)?.blue_id
            ? 'Hide agent chat — returns to the secretary stage'
            : agentChats.chats.some(
                  (x) => x.ref === checkoutSession(c)?.blue_id
                )
              ? 'Switch to this agent chat'
              : 'Open the agent session working here'
        "
        class="text-zinc-500 hover:text-sky-300"
        @click="emit('openAgent')"
      >
        <SquareTerminal class="h-3 w-3" />
      </IconButton>
      <CheckoutActionsMenu :p="p" :c="c" />
    </span>
  </div>
</template>
