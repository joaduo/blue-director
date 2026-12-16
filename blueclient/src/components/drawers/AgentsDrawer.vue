<script setup lang="ts">
import { Search } from 'lucide-vue-next'
import DrawerShell from '../ui/DrawerShell.vue'
import { formatTime } from '../../utils/format'
import IconButton from '../ui/IconButton.vue'
import SearchRow from '../ui/SearchRow.vue'
import SortMenu from '../ui/SortMenu.vue'
import AgentSessionRow from './AgentSessionRow.vue'
import { useAgentSessions } from '../../composables/useAgentSessions'
import { useAgentChatsStore } from '../../stores/agentChats'
import { agentOpKey, useAgentsStore } from '../../stores/agents'
import { useLiveStore } from '../../stores/live'
import { usePlansStore } from '../../stores/plans'
import { useSettingsStore } from '../../stores/settings'
import { useUiStore } from '../../stores/ui'

const emit = defineEmits<{ close: [] }>()

const agentChats = useAgentChatsStore()
const agents = useAgentsStore()
const live = useLiveStore()
const plans = usePlansStore()
const settings = useSettingsStore()
const ui = useUiStore()

const {
  messaging,
  draft,
  confirming,
  confirmingDelete,
  confirmingMerge,
  searchOpen,
  query,
  sortOptions,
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
} = useAgentSessions({ close: () => emit('close') })
</script>

<template>
  <DrawerShell resize-key="agents" @close="emit('close')">
    <template #title>
      <span
        class="flex min-w-0 items-center gap-1.5 text-xs font-medium uppercase tracking-wider text-zinc-400"
      >
        Agents
        <span
          class="h-1.5 w-1.5 shrink-0 rounded-full"
          :class="live.connected ? 'bg-emerald-400' : 'bg-zinc-600'"
          :title="
            live.connected
              ? 'Events live — session updates stream in real time'
              : 'Reconnecting… — session updates resume when the socket is back'
          "
        />
        <span
          class="text-zinc-600"
          title="Sessions still running"
          >{{
            agents.items.filter((s) => !s.done).length
          }}
          active</span
        >
      </span>
    </template>
    <template #actions>
      <SortMenu
        tip="Sort & group — ordering criterion, direction and grouping toggles"
        :options="sortOptions"
        :current="settings.agentSort"
        :direction="sortDirection"
        :toggles="groupToggles"
        @select="
          (v) => (settings.agentSort = v as typeof settings.agentSort)
        "
      />
      <IconButton
        tip="Search sessions — filter by title or agent name"
        :active="searchOpen"
        @click="toggleSearch"
      >
        <Search class="h-4 w-4" />
      </IconButton>
    </template>

    <SearchRow
      v-if="searchOpen"
      v-model="query"
      placeholder="Filter by title or agent…"
      @close="toggleSearch"
    />

    <ul>
      <AgentSessionRow
        v-for="s in filtered"
        :key="s.blue_id"
        :s="s"
        v-model:draft="draft"
        :chat-active="agentChats.activeRef === s.blue_id"
        :chat-listed="agentChats.chats.some((c) => c.ref === s.blue_id)"
        :plan-previewed="plans.preview?.path === draftOf(s)?.path"
        :messaging="messaging === s.blue_id"
        :confirming="confirming === s.blue_id"
        :confirming-merge="confirmingMerge === s.blue_id"
        :confirming-delete="confirmingDelete === s.blue_id"
        :mergeable="mergeable(s)"
        :op="ui.op(agentOpKey(s.blue_id))"
        @open-chat="openChat(s)"
        @view-plan="viewPlan(s)"
        @toggle-message="toggleMessage(s)"
        @send="send(s)"
        @cancel-message="closeMessage()"
        @interrupt="interrupt(s)"
        @merge="merge(s)"
        @remove="remove(s)"
      />
      <li
        v-if="!filtered.length"
        class="px-3 py-6 text-center text-xs text-zinc-600"
      >
        {{ agents.items.length ? 'No sessions match the filter.' : 'No agent sessions.' }}
      </li>
    </ul>

    <div
      class="border-t border-zinc-800 bg-zinc-800/50 px-3 py-1.5 text-[11px] font-medium uppercase tracking-wider text-zinc-400"
    >
      Activity
    </div>
    <ul class="pb-4">
      <li
        v-for="a in [...live.feed].reverse()"
        :key="a.id"
        class="px-3 py-1 text-[11px] text-zinc-400"
      >
        <span class="mr-1.5 text-zinc-600">{{
          formatTime(a.ts)
        }}</span>
        {{ a.text }}
      </li>
      <li
        v-if="!live.feed.length"
        class="px-3 py-4 text-center text-xs text-zinc-600"
      >
        No events yet.
      </li>
    </ul>
  </DrawerShell>
</template>
