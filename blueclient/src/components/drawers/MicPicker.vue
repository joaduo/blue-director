<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { Check, Mic, MicOff } from 'lucide-vue-next'
import { useSettingsStore } from '../../stores/settings'

const settings = useSettingsStore()
const devices = ref<MediaDeviceInfo[]>([])

/** Labels only appear after mic permission is granted — before that,
 * enumerateDevices returns devices with empty labels. */
const labelsHidden = computed(
  () => devices.value.length > 0 && devices.value.every((d) => !d.label)
)

async function refresh() {
  try {
    devices.value = (
      await navigator.mediaDevices.enumerateDevices()
    ).filter((d) => d.kind === 'audioinput')
  } catch {
    devices.value = []
  }
}

/** Ask for the mic once so device labels become readable. */
async function grant() {
  try {
    const s = await navigator.mediaDevices.getUserMedia({ audio: true })
    s.getTracks().forEach((t) => t.stop())
  } catch {
    /* denied — labels stay hidden */
  }
  await refresh()
}

function select(id: string | null) {
  settings.inputDeviceId = id
}

function label(d: MediaDeviceInfo, i: number): string {
  return d.label || `Microphone ${i + 1}`
}

onMounted(() => {
  void refresh()
  navigator.mediaDevices?.addEventListener('devicechange', refresh)
})
onUnmounted(() =>
  navigator.mediaDevices?.removeEventListener('devicechange', refresh)
)
</script>

<template>
  <button
    class="flex w-full items-center gap-2 border-b border-zinc-800/60 px-3 py-2 text-left text-sm hover:bg-zinc-800/50"
    @click="select(null)"
  >
    <Check
      class="h-3.5 w-3.5"
      :class="settings.inputDeviceId === null ? 'text-sky-400' : 'invisible'"
    />
    <span class="text-zinc-200">System default</span>
  </button>

  <div
    v-if="labelsHidden"
    class="flex items-center gap-2 border-b border-zinc-800/60 px-3 py-2"
  >
    <MicOff class="h-3.5 w-3.5 shrink-0 text-zinc-600" />
    <button
      class="text-left text-xs text-sky-400 hover:underline"
      @click="grant"
    >
      Grant mic access to see device names
    </button>
  </div>
  <div
    v-else-if="!devices.length"
    class="px-3 py-3 text-xs text-zinc-600"
  >
    No microphones found.
  </div>

  <template v-else>
    <div
      v-for="(d, i) in devices"
      :key="d.deviceId || i"
      class="flex w-full cursor-pointer items-center gap-2 border-b border-zinc-800/40 px-3 py-1.5 text-left hover:bg-zinc-800/50"
      @click="select(d.deviceId)"
    >
      <Check
        class="h-3.5 w-3.5 shrink-0"
        :class="
          settings.inputDeviceId === d.deviceId
            ? 'text-sky-400'
            : 'invisible'
        "
      />
      <Mic class="h-3.5 w-3.5 shrink-0 text-zinc-500" />
      <span class="min-w-0 flex-1 truncate text-sm text-zinc-200">{{
        label(d, i)
      }}</span>
    </div>
  </template>
</template>
