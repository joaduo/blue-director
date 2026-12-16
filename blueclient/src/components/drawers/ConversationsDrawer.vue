<script setup lang="ts">
import {
  Archive,
  ArrowLeft,
  MessageSquarePlus,
  Search,
} from 'lucide-vue-next'
import DrawerShell from '../ui/DrawerShell.vue'
import IconButton from '../ui/IconButton.vue'
import OrganizePopover from '../ui/OrganizePopover.vue'
import PlanRow from './PlanRow.vue'
import ConversationRow from './ConversationRow.vue'
import SearchRow from '../ui/SearchRow.vue'
import SortMenu from '../ui/SortMenu.vue'
import ContextMenu from '../ui/ContextMenu.vue'
import { useConversationList } from '../../composables/useConversationList'
import { useAgentsStore } from '../../stores/agents'
import { convOpKey, useConversationsStore } from '../../stores/conversations'
import { usePlansStore } from '../../stores/plans'
import { useSettingsStore } from '../../stores/settings'
import { useUiStore } from '../../stores/ui'

const emit = defineEmits<{ close: [] }>()

const convs = useConversationsStore()
const plans = usePlansStore()
const agents = useAgentsStore()
const settings = useSettingsStore()
const ui = useUiStore()

const {
  searchOpen,
  query,
  projectFilter,
  tagFilter,
  organizeFor,
  sortOptions,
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
} = useConversationList({ close: () => emit('close') })
</script>

<template>
  <DrawerShell
    :title="convs.view === 'archived' ? 'Archived' : 'Conversations'"
    resize-key="conversations"
    @close="emit('close')"
  >
    <template #actions>
      <IconButton
        v-if="convs.view === 'archived'"
        tip="Back to the active conversations list"
        @click="convs.setView('active')"
      >
        <ArrowLeft class="h-4 w-4" />
      </IconButton>
      <IconButton
        v-else
        tip="Archived conversations — show the archive"
        @click="convs.setView('archived')"
      >
        <Archive class="h-4 w-4" />
      </IconButton>
      <SortMenu
        tip="Sort & group — ordering criterion, direction and grouping toggles"
        :options="sortOptions"
        :current="settings.convSort"
        :direction="sortDirection"
        :toggles="groupToggles"
        @select="
          (v) => (settings.convSort = v as typeof settings.convSort)
        "
      />
      <IconButton
        tip="Search conversations — filter by title, ref or plan name"
        :active="searchOpen"
        @click="toggleSearch"
      >
        <Search class="h-4 w-4" />
      </IconButton>
      <IconButton
        :tip="
          convs.decoupled
            ? 'New conversation — start fresh in this window only (other clients stay where they are)'
            : 'New conversation — start fresh (the current one stays in the list)'
        "
        @click="create"
      >
        <MessageSquarePlus class="h-4 w-4" />
      </IconButton>
    </template>
    <SearchRow
      v-if="searchOpen"
      v-model="query"
      placeholder="Filter by title or plan name…"
      @close="toggleSearch"
    />
    <div
      v-if="projectFilter || tagFilter"
      class="flex items-center gap-1.5 border-b border-zinc-800 px-3 py-1.5 text-[10px] text-zinc-500"
    >
      <span class="uppercase tracking-wider">Filter</span>
      <button
        v-if="projectFilter"
        class="rounded-full bg-amber-400/15 px-1.5 py-px text-amber-300 hover:bg-amber-400/25"
        title="Clear the project filter"
        @click="projectFilter = null"
      >
        {{ projectFilter }} ×
      </button>
      <button
        v-if="tagFilter"
        class="rounded-full bg-sky-400/15 px-1.5 py-px text-sky-300 hover:bg-sky-400/25"
        title="Clear the tag filter"
        @click="tagFilter = null"
      >
        #{{ tagFilter }} ×
      </button>
    </div>
    <ul>
      <template v-for="sec in sections" :key="sec.key">
      <li
        v-if="sec.label"
        class="flex items-center border-b border-zinc-800 bg-zinc-800/50 px-3 py-1.5 text-[10px] font-medium uppercase tracking-wider text-zinc-400"
        :title="sec.tip ?? undefined"
      >
        <span class="min-w-0 truncate">{{ sec.label }}</span>
        <span class="normal-case text-zinc-600"
          >&nbsp;· {{ sec.items.length }}</span
        >
        <IconButton
          v-if="sec.project"
          :tip="`New conversation here — filed under ${sec.project} from the start`"
          class="-my-1 ml-auto shrink-0"
          @click="createHere(sec.project)"
        >
          <MessageSquarePlus class="h-3 w-3" />
        </IconButton>
      </li>
      <template v-for="c in sec.items" :key="c.ref">
      <ConversationRow
        :c="c"
        v-model:rename-text="renameText"
        :active="c.ref === convs.activeRef"
        :server-current="
          c.ref === convs.serverCurrentRef && c.ref !== convs.activeRef
        "
        :busy="busy(c)"
        :queued="queuedCount(c)"
        :expanded="expanded.has(c.ref)"
        :renaming="renaming === c.ref"
        :confirming-delete="confirmingDelete === c.ref"
        :archived-view="convs.view === 'archived'"
        :decoupled="convs.decoupled"
        :op="ui.op(convOpKey(c.ref))"
        @row-click="rowClick(c)"
        @contextmenu="ctx($event, c)"
        @start-rename="startRename(c)"
        @commit-rename="commitRename()"
        @cancel-rename="cancelRename()"
        @toggle-plans="togglePlans(c.ref)"
        @archive="archiveConv(c)"
        @remove="removeConv(c)"
        @filter-project="(p) => (projectFilter = p)"
        @filter-tag="(t) => (tagFilter = t)"
      />
      <li v-if="expanded.has(c.ref)">
        <ul class="ml-4 border-l-2 border-zinc-700/70 bg-zinc-800/40">
          <PlanRow
            v-for="p in plans.plansFor(c.ref)"
            :key="p.path"
            :plan="p"
            :armed="confirmingPlan === p.path"
            @open="plans.open(p)"
            @remove="removePlan(p)"
            @open-chat="openAgentChat(p)"
            @filter-project="(p) => (projectFilter = p)"
          />
          <li
            v-if="!plans.plansFor(c.ref).length"
            class="border-b border-zinc-800/60 px-3 py-2 text-[11px] text-zinc-600"
          >
            No plan drafts.
          </li>
        </ul>
      </li>
      </template>
      </template>
      <li
        v-if="!filtered.length && !convs.loading"
        class="px-3 py-6 text-center text-xs text-zinc-600"
      >
        {{
          convs.items.length
            ? 'No conversations match the filter.'
            : convs.view === 'archived'
              ? 'No archived conversations.'
              : 'No conversations yet.'
        }}
      </li>
    </ul>
    <ContextMenu
      v-if="menu"
      :x="menu.x"
      :y="menu.y"
      :items="menu.items"
      @close="menu = null"
    />
    <OrganizePopover
      v-if="organizeFor"
      :x="organizeFor.x"
      :y="organizeFor.y"
      :title="organizeFor.conv.title || organizeFor.conv.ref"
      :projects="organizeFor.conv.projects ?? []"
      :tags="organizeFor.conv.tags ?? []"
      :project-options="agents.projects.map((p) => p.name)"
      @save="saveOrganize"
      @close="organizeFor = null"
    />
  </DrawerShell>
</template>
