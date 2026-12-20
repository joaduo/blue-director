<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { GitFork, LoaderCircle, X } from 'lucide-vue-next'
import { agent, apiErrorText } from '../../services/api'
import type { ForkMessage } from '../../services/api'
import { useUiStore } from '../../stores/ui'
import IconButton from '../ui/IconButton.vue'

/** Floating fork/quote card — opens from a bubble's fork button,
 * creates a NEW conversation seeded at the anchor
 * (`POST /conversations/{ref}/fork`). The resulting
 * `conversation_changed` switches the stage; the source is
 * untouched. */
const props = defineProps<{
  /** Conversation the fork reads from. */
  convRef: string
  /** Stored journal event id of the anchor bubble. */
  anchorEventId: number
  /** Click height — the card drops under it, clamped into view. */
  anchorY: number
}>()
const emit = defineEmits<{ close: [] }>()
const ui = useUiStore()

const RANGE_MAX = 50
const messages = ref<ForkMessage[]>([])
const loading = ref(true)
const anchorIdx = ref(-1)
const mode = ref<'quote' | 'full'>('quote')
const before = ref(0)
const after = ref(0)
const busy = ref(false)

onMounted(async () => {
  window.addEventListener('keydown', onKey)
  try {
    const res = await agent.forkMessages(props.convRef)
    messages.value = res.messages
    anchorIdx.value = res.messages.findIndex(
      (m) => m.event_id === props.anchorEventId
    )
  } catch (e) {
    ui.toast(`Fork: ${apiErrorText(e)}`, 'error')
    emit('close')
  } finally {
    loading.value = false
  }
})
onUnmounted(() => window.removeEventListener('keydown', onKey))

function onKey(e: KeyboardEvent) {
  if (e.key === 'Escape') emit('close')
}

/** Selected slice — a quote takes the slider window around the
 * anchor, a full fork everything up to it. */
const slice = computed(() => {
  if (anchorIdx.value < 0) return []
  if (mode.value === 'full')
    return messages.value.slice(0, anchorIdx.value + 1)
  const lo = Math.max(0, anchorIdx.value - before.value)
  const hi = Math.min(
    messages.value.length,
    anchorIdx.value + after.value + 1
  )
  return messages.value.slice(lo, hi)
})

const top = computed(() =>
  Math.min(
    Math.max(props.anchorY - 90, 56),
    Math.max(56, window.innerHeight - 430)
  )
)

const MODE_TIPS = {
  quote:
    'Quote — copy the selected messages into a new conversation; the agent session starts fresh with the quote as context',
  full: 'Full fork — fork the agent session itself at this message; everything up to it carries over (files are not rewound)',
} as const

async function confirm() {
  if (busy.value || anchorIdx.value < 0) return
  busy.value = true
  try {
    const res = await ui.track(
      agent.forkConversation(props.convRef, {
        mode: mode.value,
        anchor_event_id: props.anchorEventId,
        before: before.value,
        after: after.value,
      }),
      {
        pending:
          mode.value === 'full'
            ? 'Forking the agent session…'
            : 'Quoting messages…',
        ok: (r) =>
          r.fallback === 'quote'
            ? `The session couldn't fork${
                r.fallback_reason ? ` (${r.fallback_reason})` : ''
              } — “${r.title}” is a quoted copy`
            : `“${r.title}” created`,
        title: 'Fork conversation',
      }
    )
    if (res) emit('close')
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <!-- transparent veil — click outside dismisses -->
  <div class="fixed inset-0 z-40" @click="emit('close')" />
  <div
    class="fixed right-4 z-50 flex w-80 flex-col overflow-hidden rounded-xl border border-zinc-700/80 bg-zinc-900 shadow-2xl"
    :style="{ top: `${top}px` }"
    role="dialog"
    aria-label="Fork conversation"
  >
    <header
      class="flex items-center gap-2 border-b border-zinc-800 px-3 py-2"
    >
      <GitFork class="h-3.5 w-3.5 shrink-0 text-sky-400" />
      <span class="text-xs font-semibold text-zinc-200">
        Fork conversation
      </span>
      <span class="ml-auto">
        <IconButton tip="Close (Esc)" @click="emit('close')">
          <X class="h-3.5 w-3.5" />
        </IconButton>
      </span>
    </header>

    <div
      v-if="loading"
      class="flex items-center justify-center gap-2 py-8 text-xs text-zinc-500"
    >
      <LoaderCircle class="h-3.5 w-3.5 animate-spin" />
      Loading messages…
    </div>
    <div
      v-else-if="anchorIdx < 0"
      class="px-3 py-5 text-xs leading-relaxed text-zinc-500"
    >
      This bubble can't anchor a fork — its journal event isn't on
      record.
    </div>
    <template v-else>
      <div class="flex gap-1 px-3 pt-2.5">
        <button
          v-for="m in ['quote', 'full'] as const"
          :key="m"
          class="flex-1 rounded-md border px-2 py-1 text-[11px] transition-colors"
          :class="
            mode === m
              ? 'border-sky-500/60 bg-sky-500/10 text-sky-300'
              : 'border-zinc-800 text-zinc-500 hover:border-zinc-700 hover:text-zinc-300'
          "
          :title="MODE_TIPS[m]"
          @click="mode = m"
        >
          {{ m === 'quote' ? 'Quote' : 'Full fork' }}
        </button>
      </div>

      <div v-if="mode === 'quote'" class="space-y-1.5 px-3 pt-2.5">
        <label
          class="flex items-center gap-2 text-[10px] text-zinc-500"
          :title="`Messages before the anchor (0–${RANGE_MAX})`"
        >
          <span class="w-14 shrink-0 tabular-nums"
            >{{ before }} before</span
          >
          <input
            v-model.number="before"
            type="range"
            min="0"
            :max="RANGE_MAX"
            class="h-1 flex-1 accent-sky-500"
          />
        </label>
        <label
          class="flex items-center gap-2 text-[10px] text-zinc-500"
          :title="`Messages after the anchor (0–${RANGE_MAX})`"
        >
          <span class="w-14 shrink-0 tabular-nums"
            >{{ after }} after</span
          >
          <input
            v-model.number="after"
            type="range"
            min="0"
            :max="RANGE_MAX"
            class="h-1 flex-1 accent-sky-500"
          />
        </label>
      </div>

      <div
        class="mx-3 mt-2.5 max-h-44 overflow-y-auto rounded-md border border-zinc-800/70 bg-zinc-950/60"
      >
        <div
          v-for="m in slice"
          :key="m.i"
          class="flex items-start gap-1.5 border-b border-zinc-800/40 px-2 py-1 last:border-0"
        >
          <span
            class="mt-1 h-1.5 w-1.5 shrink-0 rounded-full"
            :class="m.role === 'user' ? 'bg-sky-400' : 'bg-zinc-500'"
          />
          <span
            class="min-w-0 flex-1 truncate text-[11px]"
            :class="
              m.i === anchorIdx
                ? 'font-medium text-zinc-200'
                : 'text-zinc-500'
            "
            >{{ m.preview }}</span
          >
        </div>
      </div>
      <p class="px-3 pt-1.5 text-[10px] leading-snug text-zinc-600">
        <template v-if="mode === 'quote'"
          >{{ slice.length }} message{{ slice.length === 1 ? '' : 's' }}
          copied — a fresh agent session gets them as context.</template
        >
        <template v-else
          >The agent session forks at this message — transcript and
          state up to it carry over; files are not rewound.</template
        >
      </p>

      <footer class="flex items-center justify-end gap-1.5 px-3 py-2.5">
        <button
          class="rounded-md px-2 py-1 text-[11px] text-zinc-500 transition-colors hover:text-zinc-300"
          title="Cancel (Esc)"
          @click="emit('close')"
        >
          Cancel
        </button>
        <button
          class="flex items-center gap-1.5 rounded-md bg-sky-600 px-2.5 py-1 text-[11px] font-medium text-white transition-colors hover:bg-sky-500 disabled:opacity-50"
          :disabled="busy"
          :title="
            mode === 'full'
              ? 'Fork the agent session at this message into a new conversation'
              : `Create a new conversation quoting ${slice.length} message(s)`
          "
          @click="confirm"
        >
          <LoaderCircle
            v-if="busy"
            class="h-3 w-3 animate-spin"
          />
          Create
        </button>
      </footer>
    </template>
  </div>
</template>
