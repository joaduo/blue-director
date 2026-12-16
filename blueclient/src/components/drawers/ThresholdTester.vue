<script setup lang="ts">
import { computed, onUnmounted, ref } from 'vue'
import { useSettingsStore } from '../../stores/settings'
import { useUiStore } from '../../stores/ui'

/** Live mic level meter for the silence-threshold slider: opens the
 * mic, paints RMS (same rms×6 scale the take meter uses) and marks
 * where the configured threshold cuts — nothing is recorded or
 * transcribed. Stops on toggle-off and on unmount (drawer close). */
const settings = useSettingsStore()
const ui = useUiStore()
const testing = ref(false)
const level = ref(0)

let stream: MediaStream | null = null
let audioCtx: AudioContext | null = null
let raf: number | null = null

/** Threshold marker as a fraction of the meter: the recorder flags
 * voice at rms ≥ silenceThreshold/1000 and scales level by 6. */
const mark = computed(() =>
  Math.min(1, (settings.silenceThreshold / 1000) * 6)
)
const above = computed(() => level.value >= mark.value)

async function toggle() {
  if (testing.value) {
    stop()
    return
  }
  if (!navigator.mediaDevices?.getUserMedia) {
    ui.toast('Microphone not available in this browser', 'error')
    return
  }
  try {
    stream = await navigator.mediaDevices.getUserMedia({
      audio: settings.inputDeviceId
        ? { deviceId: { exact: settings.inputDeviceId } }
        : true,
    })
  } catch {
    // Saved device gone (e.g. BT mic disconnected) → default.
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: true })
    } catch {
      stream = null
    }
  }
  if (!stream) {
    ui.toast('Microphone access denied', 'error')
    return
  }
  audioCtx = new AudioContext()
  const src = audioCtx.createMediaStreamSource(stream)
  const analyser = audioCtx.createAnalyser()
  analyser.fftSize = 2048
  src.connect(analyser)
  const data = new Float32Array(analyser.fftSize)
  const tick = () => {
    analyser.getFloatTimeDomainData(data)
    let sum = 0
    for (let i = 0; i < data.length; i++) sum += data[i] * data[i]
    level.value = Math.min(1, Math.sqrt(sum / data.length) * 6)
    raf = requestAnimationFrame(tick)
  }
  raf = requestAnimationFrame(tick)
  testing.value = true
}

function stop() {
  testing.value = false
  level.value = 0
  if (raf !== null) cancelAnimationFrame(raf)
  raf = null
  void audioCtx?.close().catch(() => {})
  audioCtx = null
  stream?.getTracks().forEach((t) => t.stop())
  stream = null
}

onUnmounted(stop)
</script>

<template>
  <div class="mt-2">
    <button
      class="rounded-md border px-2 py-1 text-[11px] transition-colors"
      :class="
        testing
          ? 'border-emerald-500/50 bg-emerald-950/40 text-emerald-300 hover:bg-emerald-900/40'
          : 'border-zinc-700 text-zinc-300 hover:bg-zinc-800'
      "
      :title="
        testing
          ? 'Stop the mic test'
          : 'Test the mic — live level against the threshold; nothing is recorded or sent'
      "
      data-testid="threshold-test"
      @click="toggle"
    >
      {{ testing ? 'Stop test' : 'Test level' }}
    </button>
    <template v-if="testing">
      <div class="relative mt-2 h-2 w-full overflow-hidden rounded-full">
        <div
          class="absolute inset-y-0 left-0 bg-red-950/70"
          :style="{ width: `${mark * 100}%` }"
        />
        <div
          class="absolute inset-y-0 right-0 bg-emerald-950/50"
          :style="{ left: `${mark * 100}%` }"
        />
        <div
          class="absolute inset-y-0 left-0 transition-[width] duration-75"
          :class="above ? 'bg-emerald-400' : 'bg-zinc-500'"
          :style="{ width: `${level * 100}%` }"
        />
        <div
          class="absolute inset-y-0 w-0.5 bg-sky-400"
          :style="{ left: `calc(${mark * 100}% - 1px)` }"
        />
      </div>
      <p class="mt-1 text-[10px] leading-snug text-zinc-600">
        Left of the marker reads as silence, right of it as voice —
        drag the slider while speaking to place the cut.
      </p>
    </template>
  </div>
</template>
