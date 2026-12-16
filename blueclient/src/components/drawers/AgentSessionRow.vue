<script setup lang="ts">
import {
  FileText,
  GitMerge,
  LoaderCircle,
  MessageSquare,
  OctagonX,
  Send,
  SquareTerminal,
  Trash2,
  X,
} from 'lucide-vue-next'
import IconButton from '../ui/IconButton.vue'
import OpStatusLine from '../ui/OpStatusLine.vue'
import {
  agentDotClass,
  agentStateLabel,
  agentTime,
  agentTitle,
  agentTokens,
} from '../../composables/useAgentSessions'
import type { OpState } from '../../stores/ui'
import type { AgentSession } from '../../types'

defineProps<{
  s: AgentSession
  /** This session's chat column is the active one. */
  chatActive: boolean
  /** A chat column already exists for the session (switch vs open). */
  chatListed: boolean
  /** Its assigned plan draft is the open preview column. */
  planPreviewed: boolean
  /** The follow-up input is open on this row. */
  messaging: boolean
  /** Two-step arms — interrupt / merge / delete. */
  confirming: boolean
  confirmingMerge: boolean
  confirmingDelete: boolean
  /** Finished, landed-on-nothing merge still possible. */
  mergeable: boolean
  /** In-flight/settled op on this row — amber → green/red status. */
  op?: OpState | null
}>()

const emit = defineEmits<{
  openChat: []
  viewPlan: []
  toggleMessage: []
  send: []
  cancelMessage: []
  interrupt: []
  merge: []
  remove: []
}>()

const draft = defineModel<string>('draft', { required: true })
</script>

<template>
  <li class="border-b border-zinc-800/60 px-3 py-2">
    <div
      class="flex cursor-pointer items-center gap-2 rounded-md hover:bg-zinc-800/50"
      :title="
        chatActive
          ? 'Worker console — hides the agent chat (stays in the rail)'
          : 'Worker console — opens this session’s chat column'
      "
      @click="emit('openChat')"
    >
      <span class="h-2 w-2 rounded-full" :class="agentDotClass(s)" />
      <span
        class="rounded bg-zinc-800/80 px-1 text-[9px] uppercase tracking-wide text-zinc-400"
        >{{ s.agent }}</span
      >
      <span
        class="truncate text-sm text-zinc-200"
        :title="s.title || agentTitle(s)"
        >{{ agentTitle(s) }}</span
      >
      <span class="ml-auto shrink-0 text-[10px] text-zinc-500">{{
        agentTime(s.last_activity)
      }}</span>
    </div>
    <div class="mt-0.5 flex items-center gap-2 pl-4 text-[10px] text-zinc-500">
      <OpStatusLine :op="op" />
      <span>{{ s.project }}</span>
      <span>·</span>
      <span :class="s.state === 'error' ? 'text-red-400' : ''">{{
        agentStateLabel(s)
      }}</span>
      <span v-if="agentTokens(s)">· {{ agentTokens(s) }}</span>
      <span
        v-if="s.model"
        data-testid="agent-session-model"
        class="min-w-0 truncate text-zinc-600"
        :title="`Model - ${s.agent} session runs ${s.model}`"
        >· {{ s.model }}</span
      >
      <span class="ml-auto flex items-center gap-1">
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
          :active="chatActive"
          :tip="
            chatActive
              ? 'Hide agent chat — returns to the secretary stage'
              : chatListed
                ? 'Switch to this agent chat'
                : 'Open agent chat — full history, messages, dictation'
          "
          class="shrink-0"
          :class="chatActive ? '' : 'text-zinc-500 hover:text-sky-300'"
          @click="emit('openChat')"
        >
          <SquareTerminal class="h-3.5 w-3.5" />
        </IconButton>
        <IconButton
          v-if="s.plan_path"
          :tip="
            planPreviewed
              ? 'Close the plan column'
              : 'View assigned plan — opens as a column right of this drawer'
          "
          :class="planPreviewed ? 'text-sky-300' : ''"
          @click="emit('viewPlan')"
        >
          <FileText class="h-3.5 w-3.5" />
        </IconButton>
        <IconButton
          :tip="messaging ? 'Close follow-up' : 'Send follow-up message to this session'"
          :class="messaging ? 'text-sky-300' : ''"
          @click="emit('toggleMessage')"
        >
          <MessageSquare class="h-3.5 w-3.5" />
        </IconButton>
        <IconButton
          v-if="!s.done"
          :armed="confirming"
          :tip="
            confirming
              ? 'Confirm interrupt — stops the current turn'
              : 'Interrupt current turn'
          "
          :class="confirming ? 'text-red-300' : 'text-zinc-500 hover:text-red-300'"
          @click="emit('interrupt')"
        >
          <OctagonX class="h-3.5 w-3.5" />
        </IconButton>
        <IconButton
          v-if="mergeable"
          :armed="confirmingMerge"
          :tip="
            confirmingMerge
              ? 'Confirm merge — merges this session’s checkout branch into the principal repo’s default branch'
              : 'Merge to main — merges this session’s checkout branch into the principal repo’s default branch'
          "
          :class="
            confirmingMerge ? 'text-red-300' : 'text-zinc-500 hover:text-sky-300'
          "
          @click="emit('merge')"
        >
          <GitMerge class="h-3.5 w-3.5" />
        </IconButton>
        <IconButton
          v-if="s.done"
          :armed="confirmingDelete"
          :tip="
            confirmingDelete
              ? s.plan_path
                ? 'Confirm delete — purges the session for real (journal, index, agent-side state) and removes its plan draft'
                : 'Confirm delete — purges the session for real (journal, index, agent-side state)'
              : 'Delete session — permanently removes it'
          "
          :class="
            confirmingDelete ? 'text-red-300' : 'text-zinc-500 hover:text-red-300'
          "
          :disabled="op?.phase === 'ok'"
          @click="emit('remove')"
        >
          <Trash2 class="h-3.5 w-3.5" />
        </IconButton>
        </template>
      </span>
    </div>
    <div v-if="messaging" class="mt-1.5 flex items-center gap-1.5 pl-4">
      <input
        v-model="draft"
        class="min-w-0 flex-1 rounded-md border border-zinc-700 bg-zinc-900 px-2 py-1 text-xs text-zinc-200 outline-none placeholder:text-zinc-600 focus:border-sky-600"
        placeholder="Follow-up for the agent…"
        @keydown.enter="emit('send')"
        @keydown.esc="emit('cancelMessage')"
      />
      <IconButton tip="Send follow-up (Enter)" class="text-sky-300" @click="emit('send')">
        <Send class="h-3.5 w-3.5" />
      </IconButton>
      <IconButton tip="Cancel" class="text-zinc-500" @click="emit('cancelMessage')">
        <X class="h-3.5 w-3.5" />
      </IconButton>
    </div>
  </li>
</template>
