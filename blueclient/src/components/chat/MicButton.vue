<script setup lang="ts">
import { storeToRefs } from 'pinia'
import { Loader2, Mic, X } from 'lucide-vue-next'
import IconButton from '../ui/IconButton.vue'
import { useSettingsStore } from '../../stores/settings'
import { useTakeStore } from '../../stores/take'
import { useUiStore } from '../../stores/ui'

const emit = defineEmits<{
  transcript: [text: string, ref: string | null]
  silence: []
}>()

const ui = useUiStore()
const settings = useSettingsStore()
const take = useTakeStore()
const rec = take.rec
const { transcribing } = storeToRefs(take)

async function toggle() {
  if (!rec.supported) {
    ui.toast('MediaRecorder not supported in this browser', 'error')
    return
  }
  if (!rec.recording.value) {
    if (
      !(await rec.start(
        { voiceRms: settings.silenceThreshold / 1000 },
        settings.inputDeviceId,
        {
          trim: settings.trimSilences
            ? { maxPauseMs: settings.trimPauseMs }
            : undefined,
          compress: settings.compressUpload,
          bitrateKbps: settings.uploadBitrateKbps,
        }
      ))
    ) {
      ui.toast('Microphone access denied', 'error')
    }
    return
  }
  const t = await stopTake()
  if (t) emit('transcript', t.text, t.ref)
}

/** Stop the in-flight take and return its transcript + the
 * conversation it was pinned to (null text on empty/failure; a
 * pure-silence take emits 'silence'). Exposed so the composer can end
 * dictation from the send button and ship the transcript with the
 * typed draft in one tap. Shares the take store's transcribe path —
 * a take started in voice mode ends here identically. */
async function stopTake(): Promise<{
  text: string
  ref: string | null
} | null> {
  const r = await take.stopAndTranscribe()
  if (r.kind === 'silent') {
    emit('silence')
    return null
  }
  return r.kind === 'text' ? { text: r.text, ref: r.ref } : null
}

defineExpose({ stopTake })
</script>

<template>
  <div class="flex items-center gap-1">
    <IconButton
      :tip="
        rec.recording.value
          ? `Stop recording (${rec.seconds.value}s) — transcribe via voice server`
          : 'Record voice message (browser mic → server STT)'
      "
      :active="rec.recording.value"
      :disabled="transcribing"
      @click="toggle"
    >
      <Loader2 v-if="transcribing" class="h-4 w-4 animate-spin" />
      <span v-else class="relative block">
        <Mic class="h-4 w-4" />
        <span
          v-if="rec.recording.value"
          class="absolute -right-1 -top-1 h-2 w-2 animate-pulse rounded-full bg-red-500"
        />
      </span>
    </IconButton>
    <IconButton
      v-if="rec.recording.value"
      tip="Cancel recording — discard the take, nothing is transcribed or sent"
      @click="rec.cancel()"
    >
      <X class="h-4 w-4 text-red-400" />
    </IconButton>
    <span
      v-if="rec.recording.value"
      class="w-8 text-[10px] tabular-nums text-red-400"
      >{{ rec.seconds }}s</span
    >
  </div>
</template>
