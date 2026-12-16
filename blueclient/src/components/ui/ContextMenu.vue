<script setup lang="ts">
export interface MenuItem {
  label: string
  danger?: boolean
  action: () => void
}

defineProps<{ x: number; y: number; items: MenuItem[] }>()
const emit = defineEmits<{ close: [] }>()

function run(it: MenuItem) {
  it.action()
  emit('close')
}
</script>

<template>
  <div
    class="fixed inset-0 z-40"
    @click="emit('close')"
    @contextmenu.prevent="emit('close')"
  >
    <div
      class="absolute min-w-36 rounded-md border border-zinc-700 bg-zinc-900 py-1 shadow-xl"
      :style="{ left: `${x}px`, top: `${y}px` }"
    >
      <button
        v-for="(it, i) in items"
        :key="i"
        class="block w-full px-3 py-1.5 text-left text-xs hover:bg-zinc-800"
        :class="it.danger ? 'text-red-400' : 'text-zinc-200'"
        @click="run(it)"
      >
        {{ it.label }}
      </button>
    </div>
  </div>
</template>
