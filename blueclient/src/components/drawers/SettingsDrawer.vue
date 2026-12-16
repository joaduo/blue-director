<script setup lang="ts">
import { ref } from 'vue'
import DrawerShell from '../ui/DrawerShell.vue'
import CredentialsSection from './CredentialsSection.vue'
import MicPicker from './MicPicker.vue'
import ThresholdTester from './ThresholdTester.vue'
import VoicePicker from './VoicePicker.vue'
import { UPLOAD_BITRATES } from '../../composables/useMicRecorder'
import { useSettingsStore } from '../../stores/settings'
import { useLiveStore } from '../../stores/live'
import { useUiStore } from '../../stores/ui'
import { authUser, saveCredentials } from '../../services/auth'

const emit = defineEmits<{ close: [] }>()
const settings = useSettingsStore()
const live = useLiveStore()
const ui = useUiStore()

const serverUser = ref(authUser.value ?? '')
const serverPassword = ref('')

/** Explicit ISO-639-1 choices for the STT hint select (the
 * secretary's spoken languages — mirrors useSpeech SAMPLES). */
const STT_LANGS = ['es', 'en', 'pt', 'fr', 'de', 'it', 'ca']

async function applyServerAuth() {
  await saveCredentials(serverUser.value.trim(), serverPassword.value)
  serverPassword.value = ''
  live.reconnect()
  ui.toast(
    serverUser.value.trim()
      ? 'Credentials saved — reconnecting'
      : 'Credentials cleared — reconnecting',
    'success'
  )
}
</script>

<template>
  <DrawerShell
    title="Settings"
    resize-key="settings"
    @close="emit('close')"
  >
    <section class="border-b border-zinc-800 px-3 py-3">
      <h3
        class="mb-2 text-[11px] font-medium uppercase tracking-wider text-zinc-500"
      >
        Server access
      </h3>
      <label class="block py-1">
        <span
          class="mb-1 block text-[10px] uppercase tracking-wider text-zinc-600"
          >User</span
        >
        <input
          v-model="serverUser"
          type="text"
          autocomplete="username"
          placeholder="unset — open gate"
          class="w-full rounded border border-zinc-700 bg-zinc-950 px-2 py-1 text-sm text-zinc-200 outline-none focus:border-sky-500"
        />
      </label>
      <label class="block py-1">
        <span
          class="mb-1 block text-[10px] uppercase tracking-wider text-zinc-600"
          >Password</span
        >
        <input
          v-model="serverPassword"
          type="password"
          autocomplete="current-password"
          class="w-full rounded border border-zinc-700 bg-zinc-950 px-2 py-1 text-sm text-zinc-200 outline-none focus:border-sky-500"
        />
      </label>
      <button
        class="mt-2 rounded bg-sky-600 px-2.5 py-1 text-xs font-medium text-white transition-colors hover:bg-sky-500"
        title="Save credentials and reconnect the event bus"
        @click="applyServerAuth"
      >
        Apply
      </button>
      <p class="mt-2 text-[10px] leading-snug text-zinc-600">
        The secretary/voice `auth:` pair — stored in this browser
        (localStorage) and sent on every request. Leave empty when the
        servers run unauthenticated.
      </p>
    </section>

    <CredentialsSection />

    <section class="border-b border-zinc-800 px-3 py-3">
      <h3
        class="mb-2 text-[11px] font-medium uppercase tracking-wider text-zinc-500"
      >
        Voice mode
      </h3>
      <label
        class="flex cursor-pointer items-center justify-between gap-2 py-1 text-sm text-zinc-200"
      >
        Hands-free loop (mic reopens after each reply)
        <input
          v-model="settings.handsFree"
          type="checkbox"
          class="h-4 w-4 accent-sky-500"
        />
      </label>
      <div class="pl-4">
        <label
          class="flex items-center justify-between gap-2 py-1 text-sm"
          :class="
            settings.handsFree
              ? 'cursor-pointer text-zinc-200'
              : 'pointer-events-none text-zinc-600'
          "
        >
          End turn on silence (VAD)
          <input
            v-model="settings.vad"
            type="checkbox"
            :disabled="!settings.handsFree"
            class="h-4 w-4 accent-sky-500"
          />
        </label>
        <div v-if="settings.handsFree && settings.vad" class="py-1">
          <div
            class="flex items-center justify-between text-sm text-zinc-200"
          >
            Silence duration
            <span class="text-xs tabular-nums text-zinc-500"
              >{{ settings.vadSilenceMs }} ms</span
            >
          </div>
          <input
            v-model.number="settings.vadSilenceMs"
            type="range"
            min="500"
            max="8000"
            step="100"
            class="mt-1 w-full accent-sky-500"
          />
          <div
            class="mt-2 flex items-center justify-between text-sm text-zinc-200"
          >
            No-speech timeout
            <span class="text-xs tabular-nums text-zinc-500"
              >{{ Math.round(settings.noSpeechTimeoutMs / 1000) }}s</span
            >
          </div>
          <input
            v-model.number="settings.noSpeechTimeoutMs"
            type="range"
            min="3000"
            max="20000"
            step="1000"
            class="mt-1 w-full accent-sky-500"
          />
          <div
            class="mt-2 flex items-center justify-between text-sm text-zinc-200"
          >
            Auto-pause after silent takes
            <span class="text-xs tabular-nums text-zinc-500">{{
              settings.autoPauseTakes === 0
                ? 'off'
                : settings.autoPauseTakes
            }}</span>
          </div>
          <input
            v-model.number="settings.autoPauseTakes"
            type="range"
            min="0"
            max="10"
            step="1"
            class="mt-1 w-full accent-sky-500"
          />
        </div>
        <p v-else-if="settings.handsFree" class="text-[10px] text-zinc-600">
          VAD off — tap the button to end each turn; the mic reopens
          by itself.
        </p>
      </div>
      <div class="py-1">
        <div
          class="flex items-center justify-between text-sm text-zinc-200"
        >
          Silence threshold
          <span class="text-xs tabular-nums text-zinc-500"
            >{{ settings.silenceThreshold }}</span
          >
        </div>
        <input
          v-model.number="settings.silenceThreshold"
          type="range"
          min="5"
          max="100"
          step="5"
          class="mt-1 w-full accent-sky-500"
        />
        <p class="mt-1 text-[10px] leading-snug text-zinc-600">
          Takes that never cross this level are pure silence — they are
          dropped before reaching Whisper.
        </p>
        <ThresholdTester />
      </div>
      <div class="py-1">
        <label
          class="flex cursor-pointer items-center justify-between gap-2 py-1 text-sm text-zinc-200"
        >
          Trim silences before upload
          <input
            v-model="settings.trimSilences"
            type="checkbox"
            class="h-4 w-4 accent-sky-500"
          />
        </label>
        <div v-if="settings.trimSilences" class="pl-4">
          <div
            class="flex items-center justify-between text-sm text-zinc-200"
          >
            Keep pauses up to
            <span class="text-xs tabular-nums text-zinc-500"
              >{{ settings.trimPauseMs }} ms</span
            >
          </div>
          <input
            v-model.number="settings.trimPauseMs"
            type="range"
            min="200"
            max="4000"
            step="100"
            class="mt-1 w-full accent-sky-500"
          />
          <p class="mt-1 text-[10px] leading-snug text-zinc-600">
            Longer pauses collapse to a short breath instead of
            shipping dead air to Whisper.
          </p>
        </div>
      </div>
      <div class="py-1">
        <label
          class="flex cursor-pointer items-center justify-between gap-2 py-1 text-sm text-zinc-200"
          title="Network saver - Upload the browser's native Opus recording instead of WAV (~10× smaller on slow networks; pointless on localhost). Replaces client-side trimming: the server's VAD gate drops the silence"
        >
          Network saver
          <input
            v-model="settings.compressUpload"
            type="checkbox"
            class="h-4 w-4 accent-sky-500"
          />
        </label>
        <div
          v-if="settings.compressUpload"
          class="flex items-center justify-between gap-2 pl-4 text-sm text-zinc-200"
        >
          Opus bitrate
          <select
            v-model.number="settings.uploadBitrateKbps"
            class="rounded border border-zinc-700 bg-zinc-900 px-1 py-0.5 text-xs text-zinc-200 hover:border-sky-500"
            title="Opus bitrate - Encoder bitrate for compressed takes (24 kbps is transparent for speech)"
          >
            <option v-for="k in UPLOAD_BITRATES" :key="k" :value="k">
              {{ k }} kbps
            </option>
          </select>
        </div>
      </div>
      <div class="py-1">
        <div
          class="flex items-center justify-between gap-2 text-sm text-zinc-200"
        >
          STT language hint
          <select
            v-model="settings.sttLangHint"
            class="rounded border border-zinc-700 bg-zinc-900 px-1 py-0.5 text-xs text-zinc-200 hover:border-sky-500"
            title="STT language hint - Language sent to Whisper on upload; Auto leaves detection to Whisper"
          >
            <option value="none">Auto (detect)</option>
            <option value="tts">Same as TTS voice</option>
            <option v-for="l in STT_LANGS" :key="l" :value="l">
              {{ l }}
            </option>
          </select>
        </div>
      </div>
      <div class="py-1">
        <div
          class="flex items-center justify-between text-sm text-zinc-200"
        >
          Speech rate
          <span class="text-xs tabular-nums text-zinc-500"
            >{{ settings.speechRate.toFixed(1) }}x</span
          >
        </div>
        <input
          v-model.number="settings.speechRate"
          type="range"
          min="0.5"
          max="2"
          step="0.1"
          class="mt-1 w-full accent-sky-500"
        />
      </div>
      <div class="py-1">
        <div
          class="flex items-center justify-between text-sm text-zinc-200"
        >
          Speech catch-up window
          <span class="text-xs tabular-nums text-zinc-500"
            >{{ settings.speechCatchupTtlMin }}min</span
          >
        </div>
        <input
          v-model.number="settings.speechCatchupTtlMin"
          type="range"
          min="0"
          max="60"
          step="5"
          class="mt-1 w-full accent-sky-500"
        />
        <p class="mt-1 text-[10px] leading-snug text-zinc-600">
          A reply to your own message that arrived while disconnected
          is still spoken if it is younger than this.
        </p>
      </div>
      <label
        class="flex cursor-pointer items-center justify-between gap-2 py-1 text-sm text-zinc-200"
        title="Speak automated replies - Read aloud the secretary's replies to automated events (a dispatched agent finished) when this client is the one the server picks"
      >
        Speak automated replies
        <input
          v-model="settings.speakAutomated"
          type="checkbox"
          class="h-4 w-4 accent-sky-500"
        />
      </label>
      <p class="mt-1 text-[10px] leading-snug text-zinc-600">
        In hands-free, say "stop" or "parar" to stop listening.
      </p>
    </section>

    <section>
      <h3
        class="border-b border-zinc-800 px-3 py-2 text-[11px] font-medium uppercase tracking-wider text-zinc-500"
      >
        Microphone
      </h3>
      <MicPicker />
      <p class="px-3 py-2 text-[10px] leading-snug text-zinc-600">
        Browser mic for takes and the remote button — the voice
        server's device stays configured in `config.yaml`.
      </p>
    </section>

    <section>
      <h3
        class="border-b border-zinc-800 px-3 py-2 text-[11px] font-medium uppercase tracking-wider text-zinc-500"
      >
        Voice &amp; language
      </h3>
      <VoicePicker />
    </section>
  </DrawerShell>
</template>
