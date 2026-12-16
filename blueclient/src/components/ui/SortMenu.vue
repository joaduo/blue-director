<script setup lang="ts">
import { ref } from 'vue'
import { ArrowDown, ArrowUp, ArrowUpDown, Check } from 'lucide-vue-next'
import IconButton from './IconButton.vue'

export interface SortOption {
  value: string
  label: string
  tip: string
}

export interface SortToggle {
  label: string
  tip: string
  checked: boolean
  onToggle: () => void
}

/** Asc/desc flipper — clicking swaps the direction and the entry's
 * own label/icon reports the state now in force. */
export interface SortDirection {
  ascending: boolean
  tip?: string
  onToggle: () => void
}

/** The drawers' sort/group menu (the AgentsDrawer pattern): an
 * ArrowUpDown IconButton that drops a compositor-style menu —
 * exclusive criteria with a check on the active one, then optional
 * extras that stack on top: a direction flipper and boolean toggles. */
defineProps<{
  tip: string
  options: readonly SortOption[]
  current: string
  direction?: SortDirection
  toggles?: readonly SortToggle[]
}>()
const emit = defineEmits<{ select: [value: string] }>()

const open = ref(false)

function pick(value: string) {
  emit('select', value)
  open.value = false
}
</script>

<template>
  <div class="relative">
    <IconButton :tip="tip" :active="open" @click="open = !open">
      <ArrowUpDown class="h-3.5 w-3.5" />
    </IconButton>
    <template v-if="open">
      <div class="fixed inset-0 z-40" @click="open = false" />
      <div
        class="absolute right-0 top-full z-50 mt-1 min-w-52 rounded-md border border-zinc-700 bg-zinc-900 py-1 shadow-xl"
      >
        <button
          v-for="o in options"
          :key="o.value"
          class="flex w-full items-center gap-2 px-3 py-1.5 text-left text-xs text-zinc-200 hover:bg-zinc-800"
          :title="o.tip"
          @click="pick(o.value)"
        >
          <Check
            class="h-3.5 w-3.5 shrink-0"
            :class="current === o.value ? 'text-sky-400' : 'invisible'"
          />
          {{ o.label }}
        </button>
        <template v-if="direction || toggles?.length">
          <div class="my-1 border-t border-zinc-800" />
          <button
            v-if="direction"
            class="flex w-full items-center gap-2 px-3 py-1.5 text-left text-xs text-zinc-200 hover:bg-zinc-800"
            :title="
              direction.tip ??
              'Flip the sort direction — applies to the selected criterion'
            "
            @click="direction.onToggle()"
          >
            <component
              :is="direction.ascending ? ArrowUp : ArrowDown"
              class="h-3.5 w-3.5 shrink-0 text-sky-400"
            />
            {{ direction.ascending ? 'Ascending' : 'Descending' }}
          </button>
          <button
            v-for="t in toggles"
            :key="t.label"
            class="flex w-full items-center gap-2 px-3 py-1.5 text-left text-xs text-zinc-200 hover:bg-zinc-800"
            :title="t.tip"
            @click="t.onToggle()"
          >
            <Check
              class="h-3.5 w-3.5 shrink-0"
              :class="t.checked ? 'text-sky-400' : 'invisible'"
            />
            {{ t.label }}
          </button>
        </template>
      </div>
    </template>
  </div>
</template>
