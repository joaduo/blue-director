<script setup lang="ts">
import { computed, ref } from 'vue'
import {
  Brain,
  ChevronRight,
  FileEdit,
  FileText,
  Globe,
  Search,
  Terminal,
  Wrench,
} from 'lucide-vue-next'
import type { AgentItem } from './agentItems'
import { formatTime } from '../../utils/format'

const props = defineProps<{ item: Extract<AgentItem, { t: 'tool' }> }>()

const open = ref(false)

const TOOL_ICONS: Record<string, unknown> = {
  exec: Terminal,
  bash: Terminal,
  run_command: Terminal,
  edit: FileEdit,
  write: FileEdit,
  read: FileText,
  read_file: FileText,
  grep: Search,
  search: Search,
  glob: Search,
  web_search: Globe,
  webfetch: Globe,
  thought: Brain,
}

const icon = computed(
  () =>
    TOOL_ICONS[props.item.name] ??
    (props.item.name.includes('edit') || props.item.name.includes('write')
      ? FileEdit
      : Wrench)
)

const summary = computed(() => {
  const input = props.item.input
  if (input && typeof input === 'object') {
    const rec = input as Record<string, unknown>
    const cmd = rec.command ?? rec.cmd ?? rec.path ?? rec.file_path
    if (typeof cmd === 'string' && cmd) return cmd
  }
  return props.item.title || ''
})

const inputText = computed(() => {
  const input = props.item.input
  if (input == null) return ''
  if (typeof input === 'string') return input
  try {
    return JSON.stringify(input, null, 2)
  } catch {
    return String(input)
  }
})

const fmtTs = (ts: number) => formatTime(ts * 1000)
</script>

<template>
  <div class="min-w-0">
    <button
      class="flex w-full items-center gap-1.5 rounded-md border border-zinc-800/80 bg-zinc-900/60 px-2 py-1 text-left text-[11px] transition-colors hover:border-zinc-700"
      :class="item.isError ? 'border-red-900/60' : ''"
      :title="`${item.name} — click to ${open ? 'collapse' : 'expand'} input/output`"
      @click="open = !open"
    >
      <ChevronRight
        class="h-3 w-3 shrink-0 text-zinc-600 transition-transform"
        :class="open && 'rotate-90'"
      />
      <component :is="icon" class="h-3 w-3 shrink-0 text-zinc-500" />
      <span class="shrink-0 font-medium text-zinc-400">{{
        item.name
      }}</span>
      <span
        v-if="summary"
        class="min-w-0 flex-1 truncate font-mono text-zinc-500"
        >{{ summary }}</span
      >
      <span v-else class="flex-1" />
      <span
        v-if="item.pending"
        class="shrink-0 animate-pulse text-[10px] text-amber-400"
        >running…</span
      >
      <span
        v-else-if="item.isError"
        class="shrink-0 text-[10px] text-red-400"
        >error</span
      >
      <span class="shrink-0 text-[10px] text-zinc-600">{{
        fmtTs(item.ts)
      }}</span>
    </button>

    <div
      v-if="open"
      class="mt-1 max-w-full space-y-1.5 overflow-hidden rounded-md border border-zinc-800/80 bg-zinc-950/60 p-2"
    >
      <div v-if="inputText">
        <div class="mb-0.5 text-[9px] font-medium uppercase tracking-wider text-zinc-600">
          Input
        </div>
        <pre
          class="max-h-56 overflow-auto whitespace-pre-wrap wrap-anywhere font-mono text-[11px] leading-relaxed text-zinc-300"
          >{{ inputText }}</pre
        >
      </div>
      <div v-if="item.content">
        <div class="mb-0.5 text-[9px] font-medium uppercase tracking-wider text-zinc-600">
          Output
        </div>
        <pre
          class="max-h-72 overflow-auto whitespace-pre-wrap wrap-anywhere font-mono text-[11px] leading-relaxed"
          :class="
            item.isError ? 'text-red-300' : 'text-zinc-300'
          "
          >{{ item.content }}</pre
        >
      </div>
      <div
        v-if="!inputText && !item.content"
        class="text-[10px] text-zinc-600"
      >
        No payload recorded.
      </div>
    </div>
  </div>
</template>
