<script setup lang="ts">
import {
  Archive,
  ArrowLeft,
  Check,
  ChevronRight,
  Clock,
  LoaderCircle,
  Pencil,
  Radio,
  SquareTerminal,
  Trash2,
  X,
} from 'lucide-vue-next'
import IconButton from '../ui/IconButton.vue'
import OpStatusLine from '../ui/OpStatusLine.vue'
import { convDay } from '../../composables/useConversationList'
import type { OpState } from '../../stores/ui'
import type { ConvEntry } from '../../types'

defineProps<{
  c: ConvEntry
  /** The window's focused conversation. */
  active: boolean
  /** The server-current conversation while this window is pinned
   * elsewhere (coupled clients follow it). */
  serverCurrent: boolean
  /** A turn is running there. */
  busy: boolean
  /** Prompts waiting in its queue. */
  queued: number
  /** Its plan-drafts branch is expanded. */
  expanded: boolean
  /** The inline rename editor is open on this row. */
  renaming: boolean
  /** Two-step delete arm. */
  confirmingDelete: boolean
  /** The drawer's archived view (archive button flips to unarchive). */
  archivedView: boolean
  /** This window follows its own focus — changes the delete tip. */
  decoupled: boolean
  /** In-flight/settled op on this row — amber → green/red status. */
  op?: OpState | null
}>()

const emit = defineEmits<{
  rowClick: []
  contextmenu: [ev: MouseEvent]
  startRename: []
  commitRename: []
  cancelRename: []
  togglePlans: []
  archive: []
  remove: []
  filterProject: [project: string]
  filterTag: [tag: string]
}>()

const renameText = defineModel<string>('renameText', { required: true })
</script>

<template>
  <li
    class="group cursor-pointer border-b border-zinc-800/60 px-3 py-2 hover:bg-zinc-800/50"
    :class="active && 'bg-sky-400/5'"
    :aria-current="active ? 'true' : undefined"
    @click="emit('rowClick')"
    @contextmenu.prevent="emit('contextmenu', $event)"
  >
    <div v-if="renaming" class="flex items-center gap-1">
      <input
        v-model="renameText"
        class="min-w-0 flex-1 rounded border border-zinc-700 bg-zinc-950 px-2 py-1 text-xs outline-none focus:border-sky-500/50"
        @keydown.enter="emit('commitRename')"
        @keydown.esc="emit('cancelRename')"
        @click.stop
      />
      <IconButton tip="Save" @click.stop="emit('commitRename')">
        <Check class="h-3.5 w-3.5" />
      </IconButton>
      <IconButton tip="Cancel" @click.stop="emit('cancelRename')">
        <X class="h-3.5 w-3.5" />
      </IconButton>
    </div>
    <template v-else>
      <div class="flex items-center justify-between gap-2">
        <span class="flex min-w-0 items-center gap-1.5">
          <button
            class="-ml-1 shrink-0 rounded p-1 text-zinc-500 transition-colors hover:bg-zinc-800 hover:text-zinc-200"
            :title="
              expanded
                ? 'Hide plans — collapse the plan-drafts branch'
                : 'Show plans — list this conversation’s plan drafts'
            "
            @click.stop="emit('togglePlans')"
          >
            <ChevronRight
              class="h-6 w-6 transition-transform"
              :class="expanded && 'rotate-90'"
            />
          </button>
          <span
            v-if="busy"
            class="h-1.5 w-1.5 shrink-0 animate-pulse rounded-full bg-emerald-400"
            title="Turn running — the secretary is still answering here"
            data-testid="conv-busy"
          />
          <span
            class="truncate text-sm"
            :class="active ? 'text-sky-300' : 'text-zinc-200'"
            >{{ c.title || 'untitled' }}</span
          >
          <Radio
            v-if="serverCurrent"
            class="h-3 w-3 shrink-0 text-amber-400/80"
            title="Server current — coupled clients and the voice server follow this conversation; this window shows another one"
            data-testid="conv-server-current"
          />
          <span
            v-if="queued"
            class="inline-flex shrink-0 items-center gap-0.5 rounded bg-sky-500/15 px-1 text-[10px] text-sky-300"
            :title="`${queued} queued — sent when the running turn finishes`"
            data-testid="conv-queued"
            ><Clock class="h-2.5 w-2.5" />{{ queued }}</span
          >
        </span>
        <div class="flex shrink-0 items-center gap-0.5">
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
            tip="Rename conversation"
            class="reveal-on-hover"
            @click.stop="emit('startRename')"
          >
            <Pencil class="h-3.5 w-3.5" />
          </IconButton>
          <IconButton
            v-if="archivedView"
            tip="Unarchive conversation — back to the active list"
            class="reveal-on-hover"
            @click.stop="emit('archive')"
          >
            <ArrowLeft class="h-3.5 w-3.5" />
          </IconButton>
          <IconButton
            v-else
            tip="Archive conversation — hide it from this list (nothing is deleted, it stays resumable)"
            class="reveal-on-hover"
            @click.stop="emit('archive')"
          >
            <Archive class="h-3.5 w-3.5" />
          </IconButton>
          <IconButton
            v-if="busy || queued"
            tip="Busy conversation — wait for its turn and queue to finish before deleting it"
            class="reveal-on-hover"
            disabled
          >
            <Trash2 class="h-3.5 w-3.5" />
          </IconButton>
          <IconButton
            v-else
            :armed="confirmingDelete"
            :disabled="op?.phase === 'ok'"
            :tip="
              confirmingDelete
                ? active
                  ? decoupled
                    ? 'Confirm delete — pending plans move to Archive General, realized plans and their sessions are purged; this window falls back to the server-current conversation'
                    : 'Confirm delete — pending plans move to Archive General, realized plans and their sessions are purged; switches to the next conversation'
                  : 'Confirm delete — pending plans move to Archive General, realized plans and their sessions are purged'
                : 'Delete conversation — archives pending plans, purges realized ones'
            "
            :class="
              confirmingDelete
                ? 'text-red-300'
                : 'reveal-on-hover hover:text-red-300'
            "
            @click.stop="emit('remove')"
          >
            <Trash2 class="h-3.5 w-3.5" />
          </IconButton>
          </template>
        </div>
      </div>
      <div
        class="mt-0.5 flex items-center gap-2 pl-9 text-[10px] text-zinc-500"
      >
        <OpStatusLine :op="op" />
        <span>{{ c.ref }}</span>
        <span>{{ c.msg_count }} msgs</span>
        <SquareTerminal
          v-if="c.blue_id"
          class="h-3 w-3 text-zinc-500"
          :title="`Agent-backed conversation — ${c.agent ?? 'agent'}${c.model ? ` ${c.model}` : ''} — ${c.blue_id}`"
        />
        <span
          v-if="c.agent"
          class="rounded bg-zinc-800/80 px-1 text-[9px] uppercase tracking-wide text-zinc-400"
          :title="`Runs on ${c.agent}, model ${c.model ?? 'default'}`"
          >{{ c.model ? `${c.agent} · ${c.model}` : c.agent }}</span
        >
        <span class="ml-auto">{{ convDay(c.ref) }}</span>
      </div>
      <div
        v-if="c.projects?.length || c.tags?.length"
        class="mt-1 flex flex-wrap items-center gap-1 pl-9"
      >
        <button
          v-for="p in c.projects"
          :key="p"
          class="rounded-full bg-amber-400/10 px-1.5 py-px text-[10px] text-amber-300 hover:bg-amber-400/20"
          :title="`Project ${p} — click to filter conversations by it`"
          @click.stop="emit('filterProject', p)"
        >
          {{ p }}
        </button>
        <button
          v-for="t in c.tags"
          :key="t"
          :class="
            t === 'oncall'
              ? 'rounded-full bg-rose-400/10 px-1.5 py-px text-[10px] text-rose-300 hover:bg-rose-400/20'
              : 'rounded-full bg-sky-400/10 px-1.5 py-px text-[10px] text-sky-300 hover:bg-sky-400/20'
          "
          :title="`Tag ${t} — click to filter conversations by it`"
          @click.stop="emit('filterTag', t)"
        >
          #{{ t }}
        </button>
      </div>
    </template>
  </li>
</template>
