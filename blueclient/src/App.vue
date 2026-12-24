<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import {
  AtSign,
  Bell,
  Bookmark,
  Bot,
  FileText,
  FolderGit2,
  MessagesSquare,
  Search,
  Settings,
  SquareTerminal,
} from 'lucide-vue-next'
import IconButton from './components/ui/IconButton.vue'
import SecretaryModelPicker from './components/ui/SecretaryModelPicker.vue'
import FocusToggle from './components/ui/FocusToggle.vue'
import HealthDots from './components/ui/HealthDots.vue'
import EnvBadge from './components/ui/EnvBadge.vue'
import VersionBadge from './components/ui/VersionBadge.vue'
import ToastHost from './components/ui/ToastHost.vue'
import AuthModal from './components/ui/AuthModal.vue'
import Composer from './components/chat/Composer.vue'
import AgentChatView from './components/chat/AgentChatView.vue'
import AgentFrameList from './components/chat/AgentFrameList.vue'
import ForkPicker from './components/chat/ForkPicker.vue'
import ConversationsDrawer from './components/drawers/ConversationsDrawer.vue'
import ProjectsDrawer from './components/drawers/ProjectsDrawer.vue'
import AgentsDrawer from './components/drawers/AgentsDrawer.vue'
import PlansDrawer from './components/drawers/PlansDrawer.vue'
import MentionsDrawer from './components/drawers/MentionsDrawer.vue'
import NotificationsDrawer from './components/drawers/NotificationsDrawer.vue'
import GlobalSearchDrawer from './components/drawers/GlobalSearchDrawer.vue'
import BookmarksDrawer from './components/drawers/BookmarksDrawer.vue'
import PlanDetailDrawer from './components/drawers/PlanDetailDrawer.vue'
import PlanRenderDrawer from './components/drawers/PlanRenderDrawer.vue'
import SettingsDrawer from './components/drawers/SettingsDrawer.vue'
import { useBookmarksStore } from './stores/bookmarks'
import { useChatStore } from './stores/chat'
import { useConversationsStore } from './stores/conversations'
import { useLiveStore } from './stores/live'
import { usePlansStore } from './stores/plans'
import { useAgentsStore } from './stores/agents'
import { useAgentChatsStore } from './stores/agentChats'
import { useSecretaryFramesStore } from './stores/secretaryFrames'
import { useUiStore } from './stores/ui'
import { useNotificationsStore } from './stores/notifications'
import { useSettingsStore } from './stores/settings'
import { authRequired } from './services/auth'
import { useSpeech } from './composables/useSpeech'
import {
  agentLastUsage,
  agentStateDotClass,
  agentViewState,
} from './components/chat/agentItems'

const chat = useChatStore()
const bookmarks = useBookmarksStore()
const convs = useConversationsStore()
const agents = useAgentsStore()
const agentChats = useAgentChatsStore()
const frames = useSecretaryFramesStore()
const plans = usePlansStore()
const live = useLiveStore()
const ui = useUiStore()
const notifications = useNotificationsStore()
const settings = useSettingsStore()
const speech = useSpeech()

/** Journal frames carry no detected language — recover it from the
 * chat store's agent bubble with the same text (the stored
 * agent_message echo of the same reply). */
function journalLang(text: string): string | undefined {
  const msgs = chat.messages
  for (let i = msgs.length - 1; i >= 0; i--) {
    const m = msgs[i]
    if (m.role === 'agent' && m.text === text) return m.lang
  }
  return undefined
}

/** Text of the agent message the speech pipeline is reading — the
 * journal view marks the matching assistant row (the small chat ids
 * don't map onto journal seqs). */
const speakingText = computed(() => {
  const id = speech.speakingId.value
  if (id == null) return null
  return chat.messages.find((m) => m.id === id)?.text ?? null
})

/** Prompts waiting in this conversation's server queue — rendered on
 * the stage as queued user rows. */
const stageQueued = computed(() =>
  convs.queuedFor(chat.conversationRef)
)

const stageSearchOpen = ref(false)

/** Anchor of the open fork/quote picker — a bubble's stored journal
 * event id + the click height for card placement. */
const forkAnchor = ref<{ eventId: number; y: number } | null>(null)

function onFork(eventId: number, ev: MouseEvent) {
  forkAnchor.value = { eventId, y: ev.clientY }
}

const secView = computed(() => agentViewState(frames.frames))
const secTokens = computed(() => {
  const n = agentLastUsage(frames.frames)?.total
  const num = typeof n === 'string' ? Number(n) : n
  if (typeof num !== 'number' || !Number.isFinite(num)) return ''
  return num >= 1000 ? `${(num / 1000).toFixed(1)}k tok` : `${num} tok`
})

/** Header title of the conversation on stage. */
const convTitle = computed(() =>
  convs.current
    ? convs.current.title || convs.titleOf(convs.current.ref)
    : 'Connecting…'
)

function openConversations() {
  // The secretary stage stays visible beside the agent chat column —
  // the button just toggles the drawer.
  ui.toggleDrawer('conversations')
}

/** The bookmarks rail pick — pinned docks through `ui.drawer` like
 * every other drawer; unpinned toggles the floating overlay, which
 * coexists with the docked column instead of replacing it. */
function toggleBookmarks() {
  if (settings.bookmarksPinned) ui.toggleDrawer('bookmarks')
  else ui.bookmarksFloatOpen = !ui.bookmarksFloatOpen
}

function onKeydown(e: KeyboardEvent) {
  if (e.key !== 'Escape') return
  // Columns close right-to-left: the plan render column, the plan
  // detail, the drawer that spawned it, the floating bookmarks
  // panel, then the agent chat — drawer mode just hides the column,
  // stage mode returns to the secretary stage.
  if (plans.preview && plans.renderOpen) {
    plans.renderOpen = false
  } else if (plans.preview) {
    plans.preview = null
  } else if (ui.drawer) {
    ui.drawer = null
  } else if (ui.bookmarksFloatOpen) {
    ui.bookmarksFloatOpen = false
  } else if (agentChats.activeRef) {
    agentChats.activateSecretary()
  }
}

// Plan list desyncs while the app stays mounted — re-fetch every
// time a drawer that lists plans opens. The detail column only makes
// sense beside a plan-holding list, so it closes with the rest.
watch(
  () => ui.drawer,
  (d) => {
    if (d === 'plans' || d === 'conversations') {
      void plans.refresh()
    } else {
      plans.preview = null
    }
  }
)

// Flipping the bookmarks pin migrates an open drawer between its two
// homes — the docked `ui.drawer` column and the floating overlay.
watch(
  () => settings.bookmarksPinned,
  (pinned) => {
    if (pinned && ui.bookmarksFloatOpen) {
      ui.bookmarksFloatOpen = false
      ui.drawer = 'bookmarks'
    } else if (!pinned && ui.drawer === 'bookmarks') {
      ui.drawer = null
      ui.bookmarksFloatOpen = true
    }
  }
)

onMounted(async () => {
  // The bus snapshot loads the conversation (docs/reference/event-bus.md).
  live.start()
  window.addEventListener('keydown', onKeydown)
  await Promise.allSettled([
    convs.refresh(),
    agents.refresh(),
    agents.refreshProjects(),
    plans.refresh(),
  ])
})
onUnmounted(() => window.removeEventListener('keydown', onKeydown))
</script>

<template>
  <div class="flex h-full overflow-hidden bg-zinc-950">
    <!-- icon rail -->
    <nav
      class="flex w-11 shrink-0 flex-col items-center gap-1 border-r border-zinc-800 py-2"
    >
      <HealthDots />
      <EnvBadge />
      <div class="my-1 h-px w-6 bg-zinc-800" />
      <IconButton
        tip="Secretary — conversations, list, resume, rename"
        :class="ui.unreadSecretary ? 'text-sky-300' : ''"
        :active="ui.drawer === 'conversations'"
        @click="openConversations"
      >
        <span class="relative">
          <MessagesSquare class="h-4 w-4" />
          <span
            v-if="ui.unreadSecretary"
            class="absolute -right-1 -top-1 h-1.5 w-1.5 rounded-full bg-sky-400"
          />
        </span>
      </IconButton>
      <IconButton
        tip="Projects — checkouts, plan queues and live worktree state"
        :active="ui.drawer === 'projects'"
        @click="ui.toggleDrawer('projects')"
      >
        <FolderGit2 class="h-4 w-4" />
      </IconButton>
      <IconButton
        tip="Plan drafts — preview and dispatch"
        :active="ui.drawer === 'plans'"
        @click="ui.toggleDrawer('plans')"
      >
        <FileText class="h-4 w-4" />
      </IconButton>
      <IconButton
        tip="Mentions — browse project files and plans, insert @file chips into the composer"
        :active="ui.drawer === 'mentions'"
        @click="ui.toggleDrawer('mentions')"
      >
        <AtSign class="h-4 w-4" />
      </IconButton>
      <IconButton
        tip="Bookmarks — saved messages across conversations; click one to jump to it"
        :active="ui.drawer === 'bookmarks' || ui.bookmarksFloatOpen"
        @click="toggleBookmarks"
      >
        <Bookmark class="h-4 w-4" />
      </IconButton>
      <IconButton
        tip="Search — plans, projects, conversations and agent sessions; deep body search is opt-in"
        :active="ui.drawer === 'search'"
        @click="ui.toggleDrawer('search')"
      >
        <Search class="h-4 w-4" />
      </IconButton>
      <div class="flex flex-col items-center gap-1">
        <IconButton
          tip="Agents — coding sessions, follow-ups, interrupts"
          :active="ui.drawer === 'agents'"
          @click="ui.toggleDrawer('agents')"
        >
          <Bot class="h-4 w-4" />
        </IconButton>
        <button
          v-for="c in agentChats.chats"
          :key="c.ref"
          class="relative rounded-md p-1 transition-colors"
          :class="
            agentChats.activeRef === c.ref
              ? 'bg-sky-400/10 text-sky-400'
              : 'text-zinc-500 hover:bg-zinc-800 hover:text-zinc-200'
          "
          :title="`Agent chat — ${c.title} (${c.agent})`"
          @click="agentChats.activate(c.ref)"
        >
          <SquareTerminal class="h-3.5 w-3.5" />
          <span
            v-if="c.unread"
            class="absolute -right-0.5 -top-0.5 h-1.5 w-1.5 rounded-full bg-sky-400"
          />
        </button>
      </div>
      <IconButton
        tip="Notifications — sweep reports and other notices; kill stray processes"
        :active="ui.drawer === 'notifications'"
        @click="ui.toggleDrawer('notifications')"
      >
        <span class="relative">
          <Bell class="h-4 w-4" />
          <span
            v-if="notifications.unread"
            class="absolute -right-1 -top-1 flex h-3 min-w-3 items-center justify-center rounded-full bg-amber-500 px-0.5 text-[8px] font-bold leading-none text-zinc-950"
            >{{ notifications.unread }}</span
          >
        </span>
      </IconButton>
      <IconButton
        tip="Settings — voice mode, hands-free, voice & language"
        :active="ui.drawer === 'settings'"
        @click="ui.toggleDrawer('settings')"
      >
        <Settings class="h-4 w-4" />
      </IconButton>
      <VersionBadge />
    </nav>

    <!-- drawers sit in the flex row beside the chat stage as
         left-anchored columns expanding rightward: the rail pick
         first, then the plan detail as a second column (inline from
         sm up, so they push the conversation instead of covering it;
         DrawerShell overlays below sm) -->
    <div class="relative flex min-w-0 flex-1">
      <ConversationsDrawer
        v-if="ui.drawer === 'conversations'"
        @close="ui.drawer = null"
      />
      <ProjectsDrawer
        v-else-if="ui.drawer === 'projects'"
        @close="ui.drawer = null"
      />
      <PlansDrawer
        v-else-if="ui.drawer === 'plans'"
        @close="ui.drawer = null"
      />
      <MentionsDrawer
        v-else-if="ui.drawer === 'mentions'"
        @close="ui.drawer = null"
      />
      <AgentsDrawer
        v-else-if="ui.drawer === 'agents'"
        @close="ui.drawer = null"
      />
      <BookmarksDrawer
        v-else-if="ui.drawer === 'bookmarks'"
        @close="ui.drawer = null"
      />
      <GlobalSearchDrawer
        v-else-if="ui.drawer === 'search'"
        @close="ui.drawer = null"
      />
      <NotificationsDrawer
        v-else-if="ui.drawer === 'notifications'"
        @close="ui.drawer = null"
      />
      <SettingsDrawer
        v-else-if="ui.drawer === 'settings'"
        @close="ui.drawer = null"
      />
      <!-- Floating (unpinned) bookmarks: an overlay above the docked
           columns, independent of `ui.drawer` — it stays up while
           other drawers open beneath it. Pinned mode renders in the
           chain above instead. -->
      <BookmarksDrawer
        v-if="ui.bookmarksFloatOpen"
        floating
        @close="ui.bookmarksFloatOpen = false"
      />
      <PlanDetailDrawer
        v-if="plans.preview"
        @close="plans.preview = null"
      />
      <PlanRenderDrawer
        v-if="plans.preview && plans.renderOpen"
        @close="plans.renderOpen = false"
      />
      <!-- The agent chat is a column like the other drawers — the
           secretary stage stays visible beside it until the header's
           expand button flips it into stage mode. -->
      <AgentChatView
        v-if="agentChats.activeChat && !settings.agentChatStage"
        :key="agentChats.activeChat.ref"
        :chat="agentChats.activeChat"
        mode="drawer"
      />

      <!-- chat stage -->
      <main class="relative flex min-w-0 flex-1 flex-col">
        <AgentChatView
          v-if="agentChats.activeChat && settings.agentChatStage"
          :key="agentChats.activeChat.ref"
          :chat="agentChats.activeChat"
          mode="stage"
        />
        <template v-else>
          <!-- conversation title always on top; the agent-backed
               (frames) view adds its session status on the right -->
          <header
            class="flex h-10 shrink-0 items-center gap-2 border-b border-zinc-800 px-3"
          >
            <button
              class="-mx-1 flex min-w-0 items-baseline gap-2 rounded px-1 py-0.5 transition-colors hover:bg-zinc-800/60"
              :title="`Conversation - ${convTitle}${convs.current ? ` (${convs.current.ref})` : ''} - click to list, switch or rename`"
              @click="ui.toggleDrawer('conversations')"
            >
              <span
                class="truncate text-sm font-semibold text-zinc-100"
                >{{ convTitle }}</span
              >
              <span
                v-if="convs.current"
                class="shrink-0 font-mono text-[10px] text-zinc-600"
                >{{ convs.current.ref }}</span
              >
            </button>
            <FocusToggle v-if="convs.current" />
            <span class="ml-auto flex min-w-0 shrink-0 items-center gap-2">
              <IconButton
                tip="Find in conversation — highlight matches and jump between them"
                :active="stageSearchOpen"
                @click="stageSearchOpen = !stageSearchOpen"
              >
                <Search class="h-3.5 w-3.5" />
              </IconButton>
              <SecretaryModelPicker />
              <span
                v-if="frames.active"
                class="flex min-w-0 items-center gap-2"
              >
                <SquareTerminal class="h-3.5 w-3.5 shrink-0 text-zinc-400" />
                <span
                  class="h-2 w-2 shrink-0 rounded-full"
                  :class="agentStateDotClass(secView.state)"
                />
                <span class="shrink-0 text-[10px] text-zinc-500">{{
                  frames.blueId
                }}</span>
                <span class="shrink-0 text-[10px] text-zinc-500">
                  {{ secView.state }}
                </span>
                <span
                  v-if="secTokens"
                  class="shrink-0 text-[10px] text-zinc-600"
                >
                  {{ secTokens }}
                </span>
              </span>
            </span>
          </header>
          <!-- Keyed by conversation: group-collapse overrides, thought
               expansion and scroll position are per-conversation —
               without a remount they leak across journals whose seqs
               restart at 1, hiding detail rows that should show. -->
          <AgentFrameList
            :key="chat.conversationRef ?? 'sec'"
            :frames="frames.frames"
            :offers="frames.offers"
            :records="frames.records"
            :queued="stageQueued"
            :speaking-text="speakingText"
            :lang-for="journalLang"
            :chat-ref="frames.blueId ?? 'sec-agent'"
            :has-more="frames.hasMore"
            :loading-older="frames.loadingOlder"
            :ready="frames.ready"
            :search="stageSearchOpen"
            :bookmarked="bookmarks.isBookmarked"
            :forkable="true"
            :anchor="bookmarks.pendingAnchor"
            empty-text="No messages yet — say something to the secretary."
            :on-load-older="frames.loadOlder"
            @close-search="stageSearchOpen = false"
            @toggle-bookmark="bookmarks.toggle"
            @anchor-consumed="bookmarks.pendingAnchor = null"
            @fork="onFork"
          />
          <ForkPicker
            v-if="forkAnchor && chat.conversationRef"
            :conv-ref="chat.conversationRef"
            :anchor-event-id="forkAnchor.eventId"
            :anchor-y="forkAnchor.y"
            @close="forkAnchor = null"
          />
          <Composer />
        </template>
      </main>
    </div>

    <ToastHost />
    <AuthModal v-if="authRequired" />
  </div>
</template>
