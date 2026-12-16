<script setup lang="ts">
import { onMounted, onUnmounted, ref } from 'vue'
import { agent, voice } from '../../services/api'
import { useLiveStore } from '../../stores/live'

const live = useLiveStore()
const agentOk = ref<boolean | null>(null)
const voiceOk = ref<boolean | null>(null)
const agentPort = import.meta.env.BLUEBUTTON_AGENT_PORT ?? '8766'
const voicePort = import.meta.env.BLUEBUTTON_VOICE_PORT ?? '8765'
let timer: ReturnType<typeof setInterval> | null = null

async function poll() {
  agentOk.value = await agent
    .health()
    .then(() => true)
    .catch(() => false)
  voiceOk.value = await voice
    .health()
    .then(() => true)
    .catch(() => false)
}

onMounted(() => {
  poll()
  timer = setInterval(poll, 300000)
})
onUnmounted(() => timer && clearInterval(timer))
</script>

<template>
  <div class="flex flex-col items-center gap-2 py-1">
    <span
      :title="`Agent server :${agentPort} — ${agentOk === null ? 'checking' : agentOk ? 'up' : 'down'}`"
      class="h-2 w-2 rounded-full"
      :class="
        agentOk === null
          ? 'bg-zinc-600'
          : agentOk
            ? 'bg-emerald-400'
            : 'bg-red-500'
      "
    />
    <span
      :title="`Voice satellite :${voicePort} — ${
        voiceOk === null
          ? 'checking'
          : voiceOk
            ? 'up (local mic / TTS / HUD active)'
            : 'off (optional — remote takes go to the director)'
      }`"
      class="h-2 w-2 rounded-full"
      :class="voiceOk ? 'bg-emerald-400' : 'bg-zinc-600'"
    />
    <span
      :title="`Event bus — ${
        live.macRecording
          ? 'recording on Mac'
          : live.connected
            ? 'connected (button → browser active)'
            : 'disconnected'
      }`"
      class="h-2 w-2 rounded-full"
      :class="
        live.macRecording
          ? 'animate-pulse bg-red-500'
          : live.connected
            ? 'bg-sky-400'
            : 'bg-zinc-600'
      "
    />
  </div>
</template>
