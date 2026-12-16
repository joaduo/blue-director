<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { ChevronDown, ChevronUp, Search, X } from 'lucide-vue-next'
import IconButton from './IconButton.vue'

/** The in-conversation find bar — Enter jumps forward, Shift+Enter
 * back, Esc closes. Hits are counted over every occurrence. */
defineProps<{
  modelValue: string
  index: number
  count: number
}>()
const emit = defineEmits<{
  'update:modelValue': [string]
  next: []
  prev: []
  close: []
}>()

const input = ref<HTMLInputElement | null>(null)
onMounted(() => input.value?.focus())
</script>

<template>
  <div
    class="flex shrink-0 items-center gap-1 border-b border-zinc-800 px-2 py-1"
  >
    <Search class="ml-1 h-3.5 w-3.5 shrink-0 text-zinc-500" />
    <input
      ref="input"
      :value="modelValue"
      placeholder="Find in conversation…"
      class="min-w-0 flex-1 bg-transparent px-1 py-0.5 text-xs text-zinc-200 outline-none placeholder:text-zinc-600"
      @input="emit('update:modelValue', ($event.target as HTMLInputElement).value)"
      @keydown.enter.exact="emit('next')"
      @keydown.enter.shift.exact="emit('prev')"
      @keydown.esc.stop="emit('close')"
    />
    <span class="shrink-0 text-[10px] tabular-nums text-zinc-500">
      {{ count ? index + 1 : 0 }} of {{ count }}
    </span>
    <IconButton
      tip="Previous match (Shift+Enter)"
      :disabled="!count"
      @click="emit('prev')"
    >
      <ChevronUp class="h-3.5 w-3.5" />
    </IconButton>
    <IconButton
      tip="Next match (Enter)"
      :disabled="!count"
      @click="emit('next')"
    >
      <ChevronDown class="h-3.5 w-3.5" />
    </IconButton>
    <IconButton tip="Close search (Esc)" @click="emit('close')">
      <X class="h-3.5 w-3.5" />
    </IconButton>
  </div>
</template>
