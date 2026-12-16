<script setup lang="ts">
import { computed, nextTick, onUnmounted, ref, watch } from 'vue'
import { Mic, Pencil, Trash2 } from 'lucide-vue-next'
import { useChatStore } from '../../stores/chat'
import { useConversationsStore } from '../../stores/conversations'
import { secretaryDraftKey, useDraftsStore } from '../../stores/drafts'
import { useSettingsStore } from '../../stores/settings'
import type { QueuedPrompt } from '../../types'

/** Prompts waiting in the queue of the conversation on screen: one dot
 * per prompt (hidden when none); a click opens the viewer, where each
 * one can be edited or dropped before it runs. */
const chat = useChatStore()
const convs = useConversationsStore()
const drafts = useDraftsStore()
const settings = useSettingsStore()

const MAX_DOTS = 5
/** Fixed preview length in the viewer — longer texts end with an
 * ellipsis; the full text stays on the row's tooltip. */
const SNIPPET_LEN = 80
/** Gap kept between the menu and the viewport edges. */
const EDGE = 8

const items = computed(() => convs.queuedFor(chat.conversationRef))
const open = ref(false)
/** turn_ids whose `unqueue` went out — greyed until the server's
 * `turn_unqueued` removes them (or they start anyway). */
const dropping = ref(new Set<string>())
const anchor = ref<HTMLElement | null>(null)
const menuEl = ref<HTMLElement | null>(null)
const menuStyle = ref<Record<string, string>>({})

watch(
  () => items.value.length,
  (n) => {
    if (!n) open.value = false
    const live = new Set(items.value.map((i) => i.turn_id))
    for (const t of dropping.value) if (!live.has(t)) dropping.value.delete(t)
  }
)

/** Right-align the menu to the dot and clamp it inside the viewport;
 * when the space above runs out it flips below the dot. */
async function place() {
  await nextTick()
  const a = anchor.value?.getBoundingClientRect()
  const m = menuEl.value
  if (!a || !m) return
  const w = m.offsetWidth
  const h = m.offsetHeight
  const left = Math.max(
    EDGE,
    Math.min(a.right - w, window.innerWidth - w - EDGE)
  )
  let top = a.top - h - EDGE
  if (top < EDGE) {
    top = Math.min(a.bottom + EDGE, window.innerHeight - h - EDGE)
  }
  menuStyle.value = { left: `${left}px`, top: `${Math.max(EDGE, top)}px` }
}

function drop(turnId: string) {
  if (chat.dequeue(turnId)) dropping.value.add(turnId)
}

/** Edit a waiting prompt: pull its text into the composer draft and
 * take it out of the queue — the fixed version re-queues on send. An
 * existing draft is kept, the queued text appended on a new line.
 * Editing implies typing, so voice mode drops to text mode for the
 * edit; the switch is one-way — clearing the draft does not restore
 * voice mode, the user flips back with the voice-mode button. */
function edit(q: QueuedPrompt) {
  if (!chat.dequeue(q.turn_id)) return
  dropping.value.add(q.turn_id)
  const key = secretaryDraftKey(chat.conversationRef)
  const cur = drafts.get(key)
  drafts.set(key, cur ? `${cur}\n${q.text}` : q.text)
  settings.voiceMode = false
  open.value = false
}

/** One-line preview: whitespace collapsed, hard cut at SNIPPET_LEN. */
function snippet(text: string): string {
  const t = text.replace(/\s+/g, ' ').trim()
  return t.length > SNIPPET_LEN ? `${t.slice(0, SNIPPET_LEN).trimEnd()}…` : t
}

function originLabel(source?: string): string {
  if (!source) return ''
  if (source === 'web-mic') return 'voice'
  if (source.startsWith('webclient-')) return 'web'
  return source
}

function onKey(e: KeyboardEvent) {
  if (e.key === 'Escape') open.value = false
}
watch(open, (v) => {
  if (v) {
    window.addEventListener('keydown', onKey)
    window.addEventListener('resize', place)
    void place()
  } else {
    window.removeEventListener('keydown', onKey)
    window.removeEventListener('resize', place)
  }
})
onUnmounted(() => {
  window.removeEventListener('keydown', onKey)
  window.removeEventListener('resize', place)
})
</script>

<template>
  <div v-if="items.length" class="self-center">
    <button
      ref="anchor"
      class="flex items-center gap-0.5 rounded-full border border-sky-500/30 bg-sky-500/5 px-1.5 py-1 transition-colors hover:border-sky-400/60 hover:bg-sky-500/10"
      :class="open && 'border-sky-400/70 bg-sky-500/15'"
      :title="`Queue (${items.length}) — prompts waiting for the running turn; click to view, edit or drop them`"
      data-testid="queue-indicator"
      @click="open = !open"
    >
      <span
        v-for="i in Math.min(items.length, MAX_DOTS)"
        :key="i"
        class="h-1.5 w-1.5 rounded-full bg-sky-400"
      />
      <span
        v-if="items.length > MAX_DOTS"
        class="ml-0.5 text-[9px] leading-none tabular-nums text-sky-300"
        >+{{ items.length - MAX_DOTS }}</span
      >
    </button>

    <template v-if="open">
      <div class="fixed inset-0 z-40" @click="open = false" />
      <div
        ref="menuEl"
        class="fixed z-50 w-72 max-w-[calc(100vw-16px)] rounded-lg border border-zinc-700 bg-zinc-900 py-1 shadow-xl"
        :style="menuStyle"
        data-testid="queue-viewer"
      >
        <ol class="max-h-64 overflow-y-auto">
          <li
            v-for="(q, idx) in items"
            :key="q.turn_id"
            class="group flex items-start gap-1.5 px-2 py-1.5 text-xs"
            :class="dropping.has(q.turn_id) && 'opacity-40'"
          >
            <span
              class="mt-0.5 w-4 shrink-0 text-right tabular-nums text-zinc-500"
              >{{ idx + 1 }}</span
            >
            <Mic
              v-if="q.source === 'web-mic'"
              class="mt-0.5 h-3 w-3 shrink-0 text-zinc-500"
            />
            <button
              class="min-w-0 flex-1 break-words text-left text-zinc-200 transition-colors hover:text-sky-200"
              :title="`Edit queued prompt ${idx + 1} — ${q.text}${originLabel(q.source) ? ` — from ${originLabel(q.source)}` : ''}`"
              :disabled="dropping.has(q.turn_id)"
              @click="edit(q)"
            >
              {{ snippet(q.text) }}
            </button>
            <button
              class="mt-0.5 shrink-0 rounded p-1 text-zinc-500 transition-colors hover:bg-sky-500/15 hover:text-sky-300"
              :title="`Edit queued prompt ${idx + 1} — load the text into the composer to fix and resend`"
              :disabled="dropping.has(q.turn_id)"
              @click="edit(q)"
            >
              <Pencil class="h-3.5 w-3.5" />
            </button>
            <button
              class="mt-0.5 shrink-0 rounded p-1 text-zinc-500 transition-colors hover:bg-red-500/15 hover:text-red-400"
              :title="`Drop queued prompt ${idx + 1} — it will not be sent`"
              :disabled="dropping.has(q.turn_id)"
              @click="drop(q.turn_id)"
            >
              <Trash2 class="h-3.5 w-3.5" />
            </button>
          </li>
        </ol>
      </div>
    </template>
  </div>
</template>
