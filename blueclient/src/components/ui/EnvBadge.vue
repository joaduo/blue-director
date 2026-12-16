<script setup lang="ts">
import { computed } from 'vue'

const env = import.meta.env.BLUEBUTTON_ENV ?? ''
const voicePort = import.meta.env.BLUEBUTTON_VOICE_PORT ?? '8765'
const agentPort = import.meta.env.BLUEBUTTON_AGENT_PORT ?? '8766'

const dotClass = computed(() =>
  env === 'beta'
    ? 'bg-amber-400'
    : env === 'dev'
      ? 'bg-sky-400'
      : 'bg-zinc-400'
)
const textClass = computed(() =>
  env === 'beta'
    ? 'text-amber-400'
    : env === 'dev'
      ? 'text-sky-400'
      : 'text-zinc-400'
)
</script>

<template>
  <div
    v-if="env"
    :title="`Environment '${env}' — voice :${voicePort} · agent :${agentPort}`"
    class="flex flex-col items-center gap-0.5 pb-1"
  >
    <span class="h-1.5 w-1.5 rounded-full" :class="dotClass" />
    <span
      class="text-[9px] font-semibold uppercase leading-none tracking-wide"
      :class="textClass"
      >{{ env }}</span
    >
  </div>
</template>
