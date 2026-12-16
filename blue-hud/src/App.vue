<script setup lang="ts">
import {
  computed,
  nextTick,
  onMounted,
  onUnmounted,
  ref,
  shallowRef,
} from 'vue'
import {
  AudioWaveform,
  Mic,
  MicOff,
  SlidersHorizontal,
  Trash2,
} from 'lucide-vue-next'
import SettingsPanel from './components/SettingsPanel.vue'
import {
  startAudio,
  type AudioSession,
  type AudioState,
} from './services/audio'
import { connectEvents, type EventsConn } from './services/ws'
import {
  authHeaders,
  authRequired,
  markAuthRequired,
  saveCredentials,
} from './services/auth'
import type { Annotations, BusEvent } from './types'

interface Line {
  utterance: number
  text: string
  final: boolean
  lagMs?: number
  queueMs?: number
  whisperMs?: number
  ann?: Annotations
}

const lines = ref<Line[]>([])
const connected = ref(false)
const streaming = ref(false)
const link = ref<AudioState | 'off'>('off')
const busy = ref(false)
const enriched = ref(false)
const settingsOpen = ref(false)
const toast = ref('')
const list = ref<HTMLElement>()
const user = ref('')
const pass = ref('')
const audio = shallowRef<AudioSession | null>(null)

let conn: EventsConn | null = null
let toastTimer: ReturnType<typeof setTimeout> | undefined

function showToast(msg: string) {
  toast.value = msg
  clearTimeout(toastTimer)
  toastTimer = setTimeout(() => (toast.value = ''), 5000)
}

async function scrollToEnd() {
  await nextTick()
  const el = list.value
  if (el) el.scrollTop = el.scrollHeight
}

function onEvent(ev: BusEvent) {
  if (ev.type !== 'hud_transcript') return
  const u = ev.utterance ?? 0
  const text = ev.text ?? ''
  const last = lines.value[lines.value.length - 1]
  const patch = (l: Line) => {
    l.text = text
    l.lagMs = ev.lag_ms
    l.whisperMs = ev.whisper_ms
    if (ev.annotations) {
      l.ann = ev.annotations
      l.queueMs = ev.annotations.queue_ms
    }
  }
  if (ev.phase === 'partial') {
    if (last && last.utterance === u && !last.final) {
      patch(last)
    } else {
      const l: Line = { utterance: u, text, final: false }
      patch(l)
      lines.value.push(l)
    }
  } else if (ev.phase === 'final') {
    if (last && last.utterance === u) {
      patch(last)
      last.final = true
    } else {
      const l: Line = { utterance: u, text, final: true }
      patch(l)
      lines.value.push(l)
    }
  }
  if (lines.value.length > 300) {
    lines.value.splice(0, lines.value.length - 300)
  }
  scrollToEnd()
}

/** Latest utterance's speaker similarity — the settings panel marks
 * it on the threshold slider. */
const liveScore = computed(() => {
  for (let i = lines.value.length - 1; i >= 0; i--) {
    const s = lines.value[i].ann?.speaker_score
    if (s != null) return s
  }
  return null
})

function fmtSec(ms?: number | null) {
  return ms == null ? '—' : `${(ms / 1000).toFixed(2)}s`
}

async function refreshStatus() {
  try {
    const r = await fetch('/voice/hud/status', { headers: authHeaders() })
    if (r.ok) {
      const body = await r.json()
      streaming.value = body.streaming === true
      // A session we don't own — another HUD client holds the socket.
      if (streaming.value && !audio.value) {
        link.value = 'busy'
      } else if (!streaming.value && link.value === 'busy') {
        link.value = 'off'
      }
    } else if (r.status === 401) {
      markAuthRequired()
    }
  } catch {
    // Voice server unreachable — the bus dot already says we're offline.
  }
}

function onAudioState(s: AudioState) {
  link.value = s
  if (s === 'live' || s === 'stt-down' || s === 'connecting') {
    streaming.value = true
  } else if (s === 'busy') {
    // Another client owns the stream — our socket closed itself.
    audio.value = null
    showToast('Another HUD client is already streaming')
  } else if (s === 'auth') {
    audio.value = null
    streaming.value = false
  }
}

function micError(e: unknown): string {
  const name = (e as DOMException)?.name ?? ''
  if (name === 'NotAllowedError') return 'microphone permission denied'
  if (name === 'NotFoundError' || name === 'OverconstrainedError') {
    return 'no microphone found'
  }
  if (name === 'NotReadableError') return 'microphone is in use elsewhere'
  return String(e)
}

async function toggleStreaming() {
  if (busy.value) return
  busy.value = true
  try {
    if (audio.value) {
      audio.value.stop()
      audio.value = null
      streaming.value = false
      link.value = 'off'
      return
    }
    if (link.value === 'busy') {
      // The status may be stale — resync before refusing.
      await refreshStatus()
      if (link.value === 'busy') {
        showToast('Another HUD client is already streaming')
        return
      }
    }
    try {
      audio.value = await startAudio(onAudioState, showToast)
      streaming.value = true
    } catch (e) {
      audio.value = null
      link.value = 'off'
      showToast(`Mic unavailable — ${micError(e)}`)
    }
  } finally {
    busy.value = false
  }
}

async function login() {
  await saveCredentials(user.value, pass.value)
  pass.value = ''
  conn?.disconnect()
  conn = connectEvents(onEvent, (c) => (connected.value = c))
  await refreshStatus()
}

onMounted(() => {
  conn = connectEvents(onEvent, (c) => (connected.value = c))
  refreshStatus()
})

onUnmounted(() => {
  conn?.disconnect()
  audio.value?.stop()
  audio.value = null
})
</script>

<template>
  <div class="hud">
    <header class="bar">
      <button
        class="icon"
        :class="{ active: settingsOpen }"
        :title="`${settingsOpen ? 'Hide' : 'Show'} stream settings - live STT tuning: speaker verification, VAD segmentation, partial cadence, word timestamps`"
        @click="settingsOpen = !settingsOpen"
      >
        <SlidersHorizontal :size="15" />
      </button>
      <span
        class="dot"
        :class="connected ? 'on' : 'off'"
        :title="`Bus ${connected ? 'connected' : 'disconnected — reconnecting'} - link to the secretary event bus`"
      ></span>
      <span
        class="dot"
        :class="
          link === 'live'
            ? 'live'
            : link === 'stt-down'
              ? 'down'
              : link === 'connecting'
                ? 'wait'
                : link === 'busy'
                  ? 'busy'
                  : 'off'
        "
        :title="`Streaming ${
          link === 'live'
            ? 'on — capturing mic, transcribing'
            : link === 'stt-down'
              ? 'STT down — reconnecting (audio dropped)'
              : link === 'connecting'
                ? 'connecting — opening the audio socket'
                : link === 'busy'
                  ? 'on — held by another HUD client'
                  : 'off'
        } - HUD transcription state`"
      ></span>
      <span class="grow"></span>
      <button
        class="icon"
        :class="{ active: link === 'live' }"
        :disabled="busy"
        :title="`${
          audio ? 'Stop streaming' : 'Start streaming'
        } - ${
          audio
            ? 'close the mic and the audio socket'
            : 'capture this device\'s mic and open the audio socket'
        }`"
        @click="toggleStreaming"
      >
        <MicOff v-if="audio" :size="15" />
        <Mic v-else :size="15" />
      </button>
      <button
        class="icon"
        :class="{ active: enriched }"
        :title="`${enriched ? 'Hide' : 'Show'} annotations - per-utterance timestamps, word timings, VAD confidence, pauses, energy, rate, language, question flag`"
        @click="enriched = !enriched"
      >
        <AudioWaveform :size="15" />
      </button>
      <button
        class="icon"
        title="Clear transcript - empties the visible transcript"
        @click="lines = []"
      >
        <Trash2 :size="15" />
      </button>
    </header>
    <div class="work">
      <SettingsPanel
        v-if="settingsOpen"
        :live-score="liveScore"
        @toast="showToast"
      />
      <main ref="list" class="transcript">
        <p v-if="!lines.length" class="empty">
          {{
            link === 'stt-down'
              ? 'STT down — reconnecting…'
              : streaming
                ? 'Listening…'
                : 'Start streaming to see the transcript.'
          }}
        </p>
        <div
          v-for="(l, i) in lines"
          :key="i"
          class="line"
          :class="{ partial: !l.final }"
        >
          <span class="text">{{ l.text || '…' }}</span>
          <span
            v-if="l.lagMs != null"
            class="lag"
            title="Stream lag - lag_ms: end-to-end behind live speech; q: queue_ms waited in the STT worker behind other whisper passes; w: whisper_ms transcription cost"
            >+{{ l.lagMs }}ms<template v-if="enriched"
              ><template v-if="l.queueMs != null"> q{{ l.queueMs }}</template
              ><template v-if="l.whisperMs != null"> w{{ l.whisperMs }}</template></template
          ></span>
          <div v-if="enriched && l.ann" class="ann">
            <span
              class="chip"
              title="Utterance boundaries - silero VAD start/end, relative to stream start"
              >{{ fmtSec(l.ann.start_ms) }}→{{ fmtSec(l.ann.end_ms) }}</span
            >
            <span
              v-if="l.ann.vad_conf != null"
              class="chip"
              title="VAD confidence - mean silero speech probability over the segment"
              >conf {{ l.ann.vad_conf.toFixed(2) }}</span
            >
            <span
              class="chip"
              title="Pauses - silence before/after the utterance (before: gap since the previous end; after: the tail that closed it, … while open)"
              >−{{ l.ann.pause_before_ms ?? 0 }}ms / +{{
                l.ann.pause_after_ms == null ? '…' : `${l.ann.pause_after_ms}ms`
              }}</span
            >
            <span
              v-if="l.ann.rms != null"
              class="chip"
              title="Energy - RMS of the segment audio"
              >rms {{ l.ann.rms }}</span
            >
            <span
              v-if="l.ann.wps != null"
              class="chip"
              title="Speaking rate - words per second"
              >{{ l.ann.wps }} w/s</span
            >
            <span
              v-if="l.ann.lang"
              class="chip"
              title="Language - whisper's detected language"
              >{{ l.ann.lang }}</span
            >
            <span
              v-if="l.ann.has_question_mark"
              class="chip q"
              title="Question flag - the transcribed text carries a ?"
              >?</span
            >
            <span
              v-if="l.ann.speaker"
              class="chip"
              :class="l.ann.speaker === 'me' ? 'me' : 'other'"
              :title="`Speaker verification - cosine similarity of the utterance's voice embedding vs the configured reference voice (cutoff ${l.ann.speaker_threshold ?? '—'})`"
              >{{ l.ann.speaker }}
              <template v-if="l.ann.speaker_score != null">{{
                l.ann.speaker_score.toFixed(2)
              }}</template></span
            >
            <span
              v-if="l.ann.queue_ms != null"
              class="chip"
              title="Queue wait - time the transcription job waited behind other whisper passes in the STT worker"
              >queue {{ l.ann.queue_ms }}ms</span
            >
            <span
              v-if="l.ann.speaker_ms != null"
              class="chip"
              title="Speaker time - cost of the speaker-embedding pass for this segment"
              >spk {{ l.ann.speaker_ms }}ms</span
            >
            <div v-if="l.ann.words?.length" class="words">
              <span
                v-for="(w, j) in l.ann.words"
                :key="j"
                class="word"
                :title="`${w.w} — ${w.start_ms}–${w.end_ms}ms`"
                >{{ w.w }}<span class="wt">{{ w.start_ms }}–{{ w.end_ms }}</span></span
              >
            </div>
          </div>
        </div>
      </main>
    </div>
    <div v-if="toast" class="toast">{{ toast }}</div>
    <div v-if="authRequired" class="auth">
      <form @submit.prevent="login">
        <input
          v-model="user"
          placeholder="user"
          autocomplete="username"
        />
        <input
          v-model="pass"
          type="password"
          placeholder="password"
          autocomplete="current-password"
        />
        <button type="submit">Sign in</button>
      </form>
    </div>
  </div>
</template>

<style scoped>
.hud {
  display: flex;
  flex-direction: column;
  height: 100%;
}

.bar {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 6px 10px;
  border-bottom: 1px solid #27272a;
  flex-shrink: 0;
}

.grow {
  flex: 1;
}

.dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
}
.dot.on {
  background: #34d399;
}
.dot.live {
  background: #f59e0b;
  box-shadow: 0 0 6px #f59e0b;
}
.dot.down {
  background: #f87171;
  box-shadow: 0 0 6px #f87171;
}
.dot.wait {
  background: #a1a1aa;
  animation: blink 1s ease-in-out infinite;
}
.dot.busy {
  background: #38bdf8;
}
@keyframes blink {
  50% {
    opacity: 0.3;
  }
}
.dot.off {
  background: #52525b;
}

.icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 26px;
  height: 26px;
  border-radius: 6px;
  color: #a1a1aa;
}
.icon:hover {
  color: #e4e4e7;
  background: #27272a;
}
.icon.active {
  color: #f59e0b;
}
.icon:disabled {
  opacity: 0.4;
}

.work {
  flex: 1;
  display: flex;
  min-height: 0;
}

.transcript {
  flex: 1;
  overflow-y: auto;
  padding: 14px 18px;
  font-size: 15px;
  line-height: 1.6;
}

.empty {
  color: #52525b;
  font-style: italic;
}

.line {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 8px;
}
.line.partial .text {
  color: #8b8b96;
  font-style: italic;
}
.lag {
  font-size: 10px;
  color: #52525b;
  white-space: nowrap;
}

.ann {
  flex-basis: 100%;
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  margin: 2px 0 6px;
  font-size: 10px;
  font-family: ui-monospace, monospace;
}
.chip {
  padding: 1px 6px;
  border-radius: 4px;
  background: #18181b;
  border: 1px solid #27272a;
  color: #8b8b96;
  white-space: nowrap;
}
.chip.q {
  color: #f59e0b;
  border-color: #f59e0b55;
  font-weight: 700;
}
.chip.me {
  color: #38bdf8;
  border-color: #38bdf855;
  font-weight: 700;
}
.chip.other {
  color: #fb7185;
  border-color: #fb718555;
  font-weight: 700;
}
.words {
  flex-basis: 100%;
  display: flex;
  flex-wrap: wrap;
  gap: 3px 8px;
  color: #8b8b96;
}
.word .wt {
  color: #52525b;
  margin-left: 3px;
}

.toast {
  position: fixed;
  right: 12px;
  bottom: 12px;
  max-width: 320px;
  background: #27272a;
  border: 1px solid #3f3f46;
  border-radius: 8px;
  padding: 8px 12px;
  font-size: 13px;
  color: #fca5a5;
}

.auth {
  position: fixed;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  background: rgba(9, 9, 11, 0.8);
}
.auth form {
  display: flex;
  flex-direction: column;
  gap: 8px;
  width: 220px;
}
.auth input {
  background: #18181b;
  border: 1px solid #3f3f46;
  border-radius: 6px;
  padding: 7px 10px;
  font-size: 14px;
  color: #e4e4e7;
}
.auth button {
  background: #3730a3;
  border-radius: 6px;
  padding: 7px;
  font-size: 14px;
}
.auth button:hover {
  background: #4338ca;
}
</style>
