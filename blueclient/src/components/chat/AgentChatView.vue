<script setup lang="ts">
import { computed, ref } from 'vue'
import {
  ArrowLeft,
  Bell,
  BellOff,
  ChevronDown,
  ChevronRight,
  Cpu,
  Maximize2,
  MessagesSquare,
  LoaderCircle,
  Minimize2,
  OctagonX,
  Search,
  SquareTerminal,
  X,
} from 'lucide-vue-next'
import IconButton from '../ui/IconButton.vue'
import OpStatusLine from '../ui/OpStatusLine.vue'
import AgentFrameList from './AgentFrameList.vue'
import AgentMergeCard from './AgentMergeCard.vue'
import AgentComposer from './AgentComposer.vue'
import { useIsDesktop } from '../../composables/useViewport'
import { useResizableWidth } from '../../composables/useResizableWidth'
import {
  agentLastUsage,
  agentStateDotClass,
  agentViewState,
} from './agentItems'
import { useAgentChatsStore } from '../../stores/agentChats'
import { agentOpKey, useAgentsStore } from '../../stores/agents'
import { useConversationsStore } from '../../stores/conversations'
import { useLiveStore } from '../../stores/live'
import { useSettingsStore } from '../../stores/settings'
import { useUiStore } from '../../stores/ui'
import type { AgentChat } from '../../stores/agentChats'

const props = withDefaults(
  defineProps<{
    chat: AgentChat
    /** 'stage' = the chat owns the whole main stage (classic layout);
     * 'drawer' = a resizable column beside the secretary stage, with a
     * collapsed slim header that expands into the full controls. */
    mode?: 'stage' | 'drawer'
  }>(),
  { mode: 'stage' }
)

const chats = useAgentChatsStore()
const live = useLiveStore()
const agents = useAgentsStore()
const convs = useConversationsStore()
const settings = useSettingsStore()
const ui = useUiStore()

/** In-flight/settled session op (interrupt, model switch) —
 * status line under the header controls. */
const sessionOp = computed(() => ui.op(agentOpKey(props.chat.ref)))

const drawer = computed(() => props.mode === 'drawer')
const desktop = useIsDesktop()
const { width, startResize, resetWidth } = useResizableWidth('agentChat')
/** Persisted column width — drawer mode inline (sm+) only, like
 * DrawerShell; stage mode sizes purely from `flex-1`. */
const columnStyle = computed(() =>
  width.value && desktop.value && drawer.value
    ? { width: `${width.value}px` }
    : {}
)

/** Drawer mode starts collapsed to the slim bar; clicking the bar
 * deploys the full header controls below it. Session-local. */
const headerOpen = ref(false)

/** Conversation that dispatched this plan — the chat's own answer, or
 * the session list's once it has refreshed. */
const origin = computed(
  () =>
    props.chat.conversation ??
    agents.items.find((s) => s.blue_id === props.chat.blueId)
      ?.conversation ??
    null
)
/** Live title (renames land in the conversations store first). */
const originTitle = computed(() => {
  const o = origin.value
  if (!o) return ''
  return (
    (convs.current?.ref === o.ref ? convs.current.title : null) ??
    convs.items.find((e) => e.ref === o.ref)?.title ??
    o.title ??
    o.ref
  )
})
/** Backend model catalog for this chat's agent (may be absent). */
const backendModels = computed(() => agents.models[props.chat.agent] ?? null)
/** Picker options; the current model stays listed even when the
 * catalog doesn't know it. */
const modelOptions = computed(() => {
  const list = backendModels.value?.models ?? []
  const cur = props.chat.model
  return cur && !list.some((m) => m.value === cur)
    ? [{ value: cur, name: cur }, ...list]
    : list
})
const modelLabel = computed(() => {
  const cur = props.chat.model
  if (!cur) return ''
  return modelOptions.value.find((m) => m.value === cur)?.name || cur
})
const modelTip = computed(() => {
  const bm = backendModels.value
  const how = !bm?.models.length
    ? bm?.error
      ? `model list unavailable: ${bm.error}`
      : 'no model list from the backend'
    : bm.live_switch
      ? 'switches live, mid-session'
      : 'applies by reconnecting the session (not while a turn runs)'
  return `Model (${props.chat.model ?? 'unknown'}) - ${props.chat.agent} model of this session; ${how}`
})

async function onModelChange(ev: Event) {
  const el = ev.target as HTMLSelectElement
  await chats.setModel(props.chat, el.value)
  // A refused switch keeps the old model — snap the select back.
  el.value = props.chat.model ?? ''
}

const confirming = ref(false)
const searchOpen = ref(false)

const view = computed(() => agentViewState(props.chat.frames))
const usage = computed(() => agentLastUsage(props.chat.frames))

const tokens = computed(() => {
  const n = usage.value?.total
  const num = typeof n === 'string' ? Number(n) : n
  if (typeof num !== 'number' || !Number.isFinite(num)) return ''
  return num >= 1000 ? `${(num / 1000).toFixed(1)}k tok` : `${num} tok`
})

function dotClass() {
  return agentStateDotClass(view.value.state)
}

function close() {
  chats.closeChat(props.chat.ref)
}

/** Drawer mode: hides the column (the chat stays open in the rail).
 * Stage mode: returns to the secretary stage. */
function minimize() {
  chats.activateSecretary()
}

function expandToStage() {
  settings.agentChatStage = true
}

function dockToColumn() {
  settings.agentChatStage = false
}

async function interrupt() {
  if (!confirming.value) {
    confirming.value = true
    return
  }
  confirming.value = false
  await chats.interrupt(props.chat)
}
</script>

<template>
  <!-- Drawer mode on mobile (<sm): the column overlays the stage like
       the other drawers — the scrim dims the rest and a tap hides the
       column (the chat stays open in the rail). -->
  <div
    v-if="drawer"
    class="absolute inset-0 z-20 bg-black/60 sm:hidden"
    data-testid="drawer-scrim"
    aria-hidden="true"
    @click="minimize"
  />
  <div
    class="flex min-h-0 flex-col"
    :class="
      drawer
        ? 'absolute left-0 top-0 z-30 h-full w-80 max-w-[88vw] shrink-0 border-r border-zinc-800 bg-zinc-900/98 shadow-2xl sm:relative sm:z-auto sm:max-w-none sm:shadow-none'
        : 'flex-1'
    "
    :style="columnStyle"
    data-testid="agent-chat-view"
    :data-mode="mode"
  >
    <!-- Drawer mode's slim bar: the session's vitals plus the two
         always-reachable buttons — the whole bar toggles the full
         header below it. -->
    <div
      v-if="drawer"
      class="flex h-9 shrink-0 cursor-pointer items-center gap-2 border-b border-zinc-800 px-3 transition-colors hover:bg-zinc-800/40"
      title="Session controls — click to expand the header"
      data-testid="agent-chat-headerbar"
      role="button"
      @click="headerOpen = !headerOpen"
    >
      <IconButton
        tip="Hide this column — the chat stays open in the rail"
        @click.stop="minimize"
      >
        <ArrowLeft class="h-4 w-4" />
      </IconButton>
      <SquareTerminal class="h-3.5 w-3.5 shrink-0 text-zinc-400" />
      <span
        class="h-2 w-2 shrink-0 rounded-full"
        :class="dotClass()"
      />
      <span
        class="rounded bg-zinc-800/80 px-1 text-[9px] uppercase tracking-wide text-zinc-400"
        >{{ chat.agent }}</span
      >
      <span
        class="min-w-0 truncate text-xs text-zinc-200"
        :title="chat.title"
        >{{ chat.title }}</span
      >
      <ChevronDown v-if="headerOpen" class="h-3.5 w-3.5 shrink-0 text-zinc-500" />
      <ChevronRight v-else class="h-3.5 w-3.5 shrink-0 text-zinc-500" />
      <span class="ml-auto flex shrink-0 items-center gap-0.5">
        <IconButton
          tip="Expand to stage — the chat takes over the main stage"
          @click.stop="expandToStage"
        >
          <Maximize2 class="h-3.5 w-3.5" />
        </IconButton>
        <IconButton
          tip="Close agent chat — stop tracking this session"
          class="text-zinc-500 hover:text-zinc-200"
          @click.stop="close"
        >
          <X class="h-4 w-4" />
        </IconButton>
      </span>
    </div>
    <!-- Stage mode shows the single-row header as always; drawer mode
         deploys the same controls wrapped over a few compact rows
         (identity stays in the slim bar above). -->
    <header
      v-if="!drawer || headerOpen"
      class="flex shrink-0 items-center gap-2 border-b border-zinc-800 px-3"
      :class="drawer ? 'h-auto flex-wrap gap-y-1 py-1.5' : 'h-11'"
    >
      <template v-if="!drawer">
        <IconButton
          tip="Back to secretary (Esc) — this chat stays open in the rail"
          @click="minimize"
        >
          <ArrowLeft class="h-4 w-4" />
        </IconButton>
        <SquareTerminal class="h-4 w-4 shrink-0 text-zinc-400" />
        <span
          class="h-2 w-2 shrink-0 rounded-full"
          :class="dotClass()"
        />
        <span
          class="rounded bg-zinc-800/80 px-1 text-[9px] uppercase tracking-wide text-zinc-400"
          >{{ chat.agent }}</span
        >
        <span class="min-w-0 truncate text-sm text-zinc-200">{{
          chat.title
        }}</span>
      </template>
      <button
        v-if="origin"
        class="flex min-w-0 max-w-[40%] shrink items-center gap-1 rounded px-1 py-0.5 text-[11px] text-zinc-400 transition-colors hover:bg-zinc-800 hover:text-sky-300"
        :title="`Open conversation - ${originTitle} (${origin.ref}) - back to the secretary chat that dispatched this plan`"
        @click="origin && chats.openOrigin(origin)"
      >
        <MessagesSquare class="h-3 w-3 shrink-0" />
        <span class="truncate">{{ originTitle }}</span>
      </button>
      <span class="shrink-0 text-[10px] text-zinc-500">{{
        chat.project
      }}</span>
      <label
        v-if="modelOptions.length > 1 || (modelOptions.length && !chat.model)"
        class="relative flex min-w-0 max-w-[10rem] shrink items-center gap-0.5 rounded px-1 py-0.5 text-[10px] text-zinc-400 transition-colors hover:bg-zinc-800 hover:text-sky-300"
        :class="chat.switchingModel ? 'animate-pulse text-sky-300' : ''"
        :title="modelTip"
      >
        <Cpu class="h-3 w-3 shrink-0" />
        <select
          data-testid="agent-model-select"
          class="min-w-0 cursor-pointer appearance-none truncate bg-transparent outline-none"
          :value="chat.model ?? ''"
          :disabled="chat.switchingModel"
          @change="onModelChange"
        >
          <option v-if="!chat.model" value="" disabled>model…</option>
          <option
            v-for="m in modelOptions"
            :key="m.value"
            :value="m.value"
            class="bg-zinc-900 text-zinc-200"
          >
            {{ m.name || m.value }}
          </option>
        </select>
      </label>
      <span
        v-else-if="chat.model"
        data-testid="agent-model-label"
        class="flex min-w-0 max-w-[10rem] shrink items-center gap-0.5 text-[10px] text-zinc-500"
        :title="modelTip"
      >
        <Cpu class="h-3 w-3 shrink-0" />
        <span class="truncate">{{ modelLabel }}</span>
      </span>
      <OpStatusLine :op="sessionOp" class="shrink-0" />
      <span class="shrink-0 text-[10px] text-zinc-500">
        {{ view.state }}
      </span>
      <span v-if="tokens" class="shrink-0 text-[10px] text-zinc-600">
        {{ tokens }}
      </span>
      <span class="ml-auto flex items-center gap-1.5">
        <span
          class="h-1.5 w-1.5 rounded-full"
          :class="live.connected ? 'bg-emerald-400' : 'bg-zinc-600'"
          :title="live.connected ? 'Events live' : 'Events reconnecting…'"
        />
        <IconButton
          :tip="
            chat.notify
              ? 'Mute secretary notifications — turn ends won\'t reach the secretary'
              : 'Unmute secretary notifications — turn ends reach the secretary again'
          "
          :class="chat.notify ? '' : 'text-amber-400'"
          @click="chats.setNotify(chat, !chat.notify)"
        >
          <Bell v-if="chat.notify" class="h-3.5 w-3.5" />
          <BellOff v-else class="h-3.5 w-3.5" />
        </IconButton>
        <IconButton
          tip="Find in this chat — highlight matches and jump between them"
          :active="searchOpen"
          @click="searchOpen = !searchOpen"
        >
          <Search class="h-3.5 w-3.5" />
        </IconButton>
        <IconButton
          :armed="confirming"
          :tip="
            confirming
              ? 'Confirm interrupt — stops the current turn'
              : 'Interrupt current turn'
          "
          :disabled="sessionOp?.phase === 'pending'"
          :class="
            confirming ? 'text-red-300' : 'text-zinc-500 hover:text-red-300'
          "
          @click="interrupt"
        >
          <LoaderCircle
            v-if="sessionOp?.phase === 'pending'"
            class="h-3.5 w-3.5 animate-spin"
            data-testid="op-spinner"
          />
          <OctagonX v-else class="h-3.5 w-3.5" />
        </IconButton>
        <IconButton
          v-if="!drawer"
          tip="Dock as column — the chat returns beside the secretary stage"
          @click="dockToColumn"
        >
          <Minimize2 class="h-3.5 w-3.5" />
        </IconButton>
        <IconButton
          v-if="!drawer"
          tip="Close agent chat — stop tracking this session"
          class="text-zinc-500 hover:text-zinc-200"
          @click="close"
        >
          <X class="h-4 w-4" />
        </IconButton>
      </span>
    </header>
    <AgentFrameList
      :frames="chat.frames"
      :chat-ref="chat.ref"
      :has-more="chat.hasMore"
      :loading-older="chat.loadingOlder"
      :ready="chat.ready"
      :search="searchOpen"
      :on-load-older="() => chats.loadOlder(chat)"
      @close-search="searchOpen = false"
    />
    <AgentMergeCard :chat="chat" />
    <AgentComposer :chat="chat" />
    <!-- Column resize handle (inline mode only) — same affordance as
         DrawerShell's: drag resizes, double-click resets, persisted
         under settings.drawerWidths.agentChat. -->
    <div
      v-if="drawer"
      class="absolute -right-1 top-0 z-10 hidden h-full w-2 cursor-col-resize touch-none sm:block"
      :class="width ? 'bg-sky-500/15 hover:bg-sky-500/30' : 'hover:bg-sky-500/20'"
      title="Drag to resize — double-click resets to the default width"
      data-testid="drawer-resize-handle"
      @pointerdown="startResize"
      @dblclick="resetWidth"
    />
  </div>
</template>
