<script setup lang="ts">
defineProps<{
  tip: string
  active?: boolean
  /** Two-step confirm armed: a red `?` badge marks the next click as
   * the one that executes. Callers paint the icon red themselves. */
  armed?: boolean
  disabled?: boolean
}>()
</script>

<template>
  <button
    :title="tip"
    :disabled="disabled"
    class="relative rounded-md p-1.5 transition-colors"
    :class="[
      active
        ? 'bg-sky-400/10 text-sky-400'
        : 'text-zinc-400 hover:bg-zinc-800 hover:text-zinc-100',
      disabled && 'pointer-events-none opacity-40',
    ]"
  >
    <slot />
    <span
      v-if="armed"
      class="absolute -right-0.5 -top-0.5 flex h-3 w-3 items-center justify-center rounded-full bg-red-500 text-[8px] font-bold leading-none text-white"
      >?</span
    >
  </button>
</template>
