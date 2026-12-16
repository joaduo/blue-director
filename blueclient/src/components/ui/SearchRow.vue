<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { Search, X } from 'lucide-vue-next'
import IconButton from './IconButton.vue'

/** Inline filter row a drawer's magnifier expands under the header
 * (the AgentsDrawer pattern): icon + input, Esc/X closes and the
 * parent clears the query. Mount-focused so one click starts typing. */
defineProps<{ placeholder: string; modelValue: string }>()
const emit = defineEmits<{
  'update:modelValue': [value: string]
  close: []
}>()

const input = ref<HTMLInputElement | null>(null)
onMounted(() => input.value?.focus())
</script>

<template>
  <div
    class="flex items-center gap-1.5 border-b border-zinc-800/60 px-3 py-1.5"
  >
    <div class="relative min-w-0 flex-1">
      <Search
        class="pointer-events-none absolute left-2 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-zinc-500"
      />
      <input
        ref="input"
        :value="modelValue"
        :placeholder="placeholder"
        class="w-full rounded-md border border-zinc-700 bg-zinc-900 py-1 pl-7 pr-2 text-xs text-zinc-200 outline-none placeholder:text-zinc-600 focus:border-sky-600"
        @input="
          emit(
            'update:modelValue',
            ($event.target as HTMLInputElement).value
          )
        "
        @keydown.esc.stop="emit('close')"
      />
    </div>
    <IconButton
      tip="Close search (Esc) — clears the filter"
      class="text-zinc-500"
      @click="emit('close')"
    >
      <X class="h-3.5 w-3.5" />
    </IconButton>
  </div>
</template>
