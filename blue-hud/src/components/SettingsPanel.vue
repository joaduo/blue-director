<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import {
  AlertTriangle,
  RefreshCw,
  RotateCcw,
  Save,
  Share2,
} from 'lucide-vue-next'
import { authHeaders, markAuthRequired } from '../services/auth'
import type {
  HudSettings,
  HudSettingsResponse,
  SpeakerSettings,
  StreamSettings,
} from '../types'

/** Live settings of the shared STT service's HUD stream (proxied by
 * the voice server at /voice/hud/settings). Edits PATCH immediately
 * (debounced) and are ephemeral until Save writes config.yaml. */
const props = defineProps<{
  /** Latest utterance's speaker similarity — a live reference mark on
   * the threshold slider. */
  liveScore?: number | null
}>()
const emit = defineEmits<{ (e: 'toast', msg: string): void }>()

type NumKey = Exclude<keyof StreamSettings, 'word_timestamps'>
interface NumField {
  key: NumKey
  label: string
  min: number
  max: number
  step: number
  unit: string
  tip: string
}

const SEGMENTATION: NumField[] = [
  {
    key: 'threshold', label: 'VAD threshold', min: 0.05, max: 0.95,
    step: 0.05, unit: '',
    tip: 'silero speech-probability cutoff — higher ignores more noise but clips soft speech',
  },
  {
    key: 'min_silence_ms', label: 'End silence', min: 50, max: 2000,
    step: 50, unit: 'ms',
    tip: 'continuous silence that closes an utterance — lower finalizes sooner, may split sentences',
  },
  {
    key: 'pad_ms', label: 'Pad', min: 0, max: 1000, step: 10, unit: 'ms',
    tip: 'audio kept before each detected start (also extends the closing tail)',
  },
  {
    key: 'min_speech_ms', label: 'Min speech', min: 0, max: 1000,
    step: 10, unit: 'ms',
    tip: 'utterances shorter than this are dropped',
  },
  {
    key: 'max_utterance_s', label: 'Max utterance', min: 2, max: 60,
    step: 1, unit: 's',
    tip: 'force-close over-long utterances',
  },
]
const PARTIALS: NumField[] = [
  {
    key: 'partial_min_s', label: 'First partial', min: 0, max: 3,
    step: 0.1, unit: 's',
    tip: 'speech needed before the first rolling partial',
  },
  {
    key: 'partial_interval_s', label: 'Interval', min: 0.2, max: 5,
    step: 0.1, unit: 's',
    tip: 're-transcription cadence while an utterance is open — lower is livelier but loads whisper',
  },
]

const eff = ref<HudSettings | null>(null)
const persisted = ref<HudSettings | null>(null)
const loading = ref(false)
const saving = ref(false)
const pending: { speaker: Partial<SpeakerSettings>; stream: Partial<StreamSettings> } =
  { speaker: {}, stream: {} }
let timer: ReturnType<typeof setTimeout> | undefined
let inflight = 0

const PATCH_DEBOUNCE_MS = 450

function apply(body: HudSettingsResponse) {
  eff.value = body.effective
  persisted.value = body.persisted
}

async function call(
  method: string,
  path: string,
  body?: unknown,
): Promise<HudSettingsResponse | null> {
  const headers: Record<string, string> = { ...authHeaders() }
  if (body !== undefined) headers['Content-Type'] = 'application/json'
  const r = await fetch(`/voice/hud/settings${path}`, {
    method,
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
  })
  if (r.status === 401) {
    markAuthRequired()
    return null
  }
  if (!r.ok) {
    const b = await r.json().catch(() => ({}))
    const d = typeof b.detail === 'string' ? b.detail : JSON.stringify(b.detail ?? '')
    throw new Error(d || `HTTP ${r.status}`)
  }
  return (await r.json()) as HudSettingsResponse
}

async function load() {
  if (loading.value) return
  loading.value = true
  try {
    const body = await call('GET', '')
    if (body) apply(body)
  } catch (e) {
    emit('toast', `Settings load failed — ${e}`)
  } finally {
    loading.value = false
  }
}

async function flush() {
  clearTimeout(timer)
  const body: Partial<{ speaker: Partial<SpeakerSettings>; stream: Partial<StreamSettings> }> = {}
  if (Object.keys(pending.speaker).length) body.speaker = { ...pending.speaker }
  if (Object.keys(pending.stream).length) body.stream = { ...pending.stream }
  pending.speaker = {}
  pending.stream = {}
  if (!body.speaker && !body.stream) return
  await patch(body)
}

async function patch(body: object) {
  inflight++
  try {
    const res = await call('PATCH', '', body)
    // Don't clobber edits made while this request was in flight.
    if (
      res &&
      inflight === 1 &&
      !Object.keys(pending.speaker).length &&
      !Object.keys(pending.stream).length
    ) {
      apply(res)
    } else if (res) {
      persisted.value = res.persisted
    }
    if (res?.reconnect_error) {
      emit('toast', `Stream reconnect failed — ${res.reconnect_error}`)
    }
  } catch (e) {
    emit('toast', `Settings update rejected — ${e}`)
    await load()
  } finally {
    inflight--
  }
}

function schedule() {
  clearTimeout(timer)
  timer = setTimeout(flush, PATCH_DEBOUNCE_MS)
}

function setStream<K extends keyof StreamSettings>(k: K, v: StreamSettings[K]) {
  if (!eff.value) return
  eff.value.stream[k] = v
  pending.stream[k] = v
  schedule()
}

function setSpeaker<K extends 'enabled' | 'ref' | 'threshold'>(
  k: K,
  v: SpeakerSettings[K],
) {
  if (!eff.value) return
  eff.value.speaker[k] = v
  pending.speaker[k] = v
  schedule()
}

async function save() {
  if (saving.value) return
  saving.value = true
  try {
    await flush()
    const res = await call('POST', '/save')
    if (res) apply(res)
  } catch (e) {
    emit('toast', `Settings save failed — ${e}`)
  } finally {
    saving.value = false
  }
}

async function revert() {
  const p = persisted.value
  if (!p) return
  clearTimeout(timer)
  pending.speaker = {}
  pending.stream = {}
  await patch({
    speaker: { enabled: p.speaker.enabled, ref: p.speaker.ref, threshold: p.speaker.threshold },
    stream: { ...p.stream },
  })
}

function same(a: unknown, b: unknown) {
  if (typeof a === 'number' && typeof b === 'number') {
    return Math.abs(a - b) < 1e-9
  }
  return a === b
}

function dirtyStream(k: keyof StreamSettings) {
  return !!eff.value && !!persisted.value &&
    !same(eff.value.stream[k], persisted.value.stream[k])
}
function dirtySpeaker(k: 'enabled' | 'ref' | 'threshold') {
  return !!eff.value && !!persisted.value &&
    !same(eff.value.speaker[k], persisted.value.speaker[k])
}

const dirty = computed(() => {
  if (!eff.value || !persisted.value) return false
  return (
    (['enabled', 'ref', 'threshold'] as const).some(dirtySpeaker) ||
    (Object.keys(eff.value.stream) as (keyof StreamSettings)[]).some(dirtyStream)
  )
})

/** Speaker on, ref given, but the service couldn't resolve it. */
const refUnresolved = computed(() => {
  const s = eff.value?.speaker
  return !!s && s.enabled && !!s.ref && !s.ref_path
})

function fmt(f: NumField, v: number) {
  const digits = f.step < 1 ? (f.step < 0.1 ? 2 : 1) : 0
  return `${v.toFixed(digits)}${f.unit}`
}

onMounted(load)
onUnmounted(() => {
  // Don't lose an edit made right before closing the drawer.
  if (timer) flush()
})

defineExpose({ load })
</script>

<template>
  <aside class="panel">
    <div class="head">
      <span class="title">Stream settings</span>
      <span
        class="shared"
        title="Shared STT service - edits apply to every env's HUD stream (dev and beta); takes are unaffected"
        ><Share2 :size="12"
      /></span>
      <span class="grow"></span>
      <button
        class="icon"
        :disabled="loading"
        title="Reload - fetch the service's current settings"
        @click="load"
      >
        <RefreshCw :size="13" :class="{ spin: loading }" />
      </button>
    </div>

    <div v-if="!eff" class="empty">{{ loading ? 'Loading…' : 'Unavailable' }}</div>

    <div v-else class="body">
      <section>
        <h3 title="Speaker - binary me/other verification against a reference recording; applies from the next utterance">
          Speaker
        </h3>
        <label class="row" title="Speaker verification - on/off (keeps the reference path)">
          <span class="lbl">
            Enabled<i v-if="dirtySpeaker('enabled')" class="dirty"></i>
          </span>
          <input
            type="checkbox"
            :checked="eff.speaker.enabled"
            @change="setSpeaker('enabled', ($event.target as HTMLInputElement).checked)"
          />
        </label>
        <label
          class="row col"
          :title="`Reference voice - audio path, relative to the STT service home; empty disables${eff.speaker.ref_path ? ` (resolved: ${eff.speaker.ref_path})` : ''}`"
        >
          <span class="lbl">
            Reference<i v-if="dirtySpeaker('ref')" class="dirty"></i>
            <span
              v-if="refUnresolved"
              class="warn"
              title="Reference not found on the STT service - verification is off"
              ><AlertTriangle :size="11"
            /></span>
            <span
              v-else
              class="state"
              :class="eff.speaker.active ? 'on' : 'off'"
              :title="eff.speaker.active ? 'Verifying - reference loaded' : 'Not verifying'"
            ></span>
          </span>
          <input
            class="text"
            type="text"
            spellcheck="false"
            placeholder="e.g. .storage/speaker/me.wav"
            :value="eff.speaker.ref"
            @change="setSpeaker('ref', ($event.target as HTMLInputElement).value.trim())"
          />
        </label>
        <label
          class="row col"
          title="Speaker threshold - cosine similarity >= cutoff is 'me'; the tick marks the last utterance's score"
        >
          <span class="lbl">
            Threshold<i v-if="dirtySpeaker('threshold')" class="dirty"></i>
            <span class="val">{{ eff.speaker.threshold.toFixed(2) }}</span>
          </span>
          <span class="slider">
            <input
              type="range"
              min="0"
              max="1"
              step="0.01"
              :value="eff.speaker.threshold"
              @input="setSpeaker('threshold', Number(($event.target as HTMLInputElement).value))"
            />
            <span
              v-if="props.liveScore != null"
              class="tick"
              :class="props.liveScore >= eff.speaker.threshold ? 'me' : 'other'"
              :style="{ left: `${Math.min(1, Math.max(0, props.liveScore)) * 100}%` }"
              :title="`Last speaker score ${props.liveScore.toFixed(2)}`"
            ></span>
          </span>
        </label>
      </section>

      <section>
        <h3 title="Segmentation - silero VAD utterance boundaries; applies after the automatic stream reconnect">
          Segmentation
        </h3>
        <label
          v-for="f in SEGMENTATION"
          :key="f.key"
          class="row col"
          :title="`${f.label} - ${f.tip}`"
        >
          <span class="lbl">
            {{ f.label }}<i v-if="dirtyStream(f.key)" class="dirty"></i>
            <span class="val">{{ fmt(f, eff.stream[f.key]) }}</span>
          </span>
          <input
            type="range"
            :min="f.min"
            :max="f.max"
            :step="f.step"
            :value="eff.stream[f.key]"
            @input="setStream(f.key, Number(($event.target as HTMLInputElement).value))"
          />
        </label>
      </section>

      <section>
        <h3 title="Partials - rolling re-transcription of the open utterance; applies after the automatic stream reconnect">
          Partials
        </h3>
        <label
          v-for="f in PARTIALS"
          :key="f.key"
          class="row col"
          :title="`${f.label} - ${f.tip}`"
        >
          <span class="lbl">
            {{ f.label }}<i v-if="dirtyStream(f.key)" class="dirty"></i>
            <span class="val">{{ fmt(f, eff.stream[f.key]) }}</span>
          </span>
          <input
            type="range"
            :min="f.min"
            :max="f.max"
            :step="f.step"
            :value="eff.stream[f.key]"
            @input="setStream(f.key, Number(($event.target as HTMLInputElement).value))"
          />
        </label>
      </section>

      <section>
        <h3 title="Transcription - whisper options for the stream">Transcription</h3>
        <label
          class="row"
          title="Word timestamps - per-word timings (words[], w/s); costs a DTW pass per transcription"
        >
          <span class="lbl">
            Word timestamps<i v-if="dirtyStream('word_timestamps')" class="dirty"></i>
          </span>
          <input
            type="checkbox"
            :checked="eff.stream.word_timestamps"
            @change="setStream('word_timestamps', ($event.target as HTMLInputElement).checked)"
          />
        </label>
      </section>
    </div>

    <div v-if="eff" class="foot">
      <button
        class="icon"
        :disabled="!dirty"
        title="Revert - restore the values saved in config.yaml"
        @click="revert"
      >
        <RotateCcw :size="14" />
      </button>
      <span class="grow"></span>
      <button
        class="icon save"
        :class="{ active: dirty }"
        :disabled="!dirty || saving"
        title="Save - write these settings to the shared config.yaml (rewrites the file: hand-written comments are lost)"
        @click="save"
      >
        <Save :size="14" />
      </button>
    </div>
  </aside>
</template>

<style scoped>
.panel {
  width: 240px;
  flex-shrink: 0;
  display: flex;
  flex-direction: column;
  border-right: 1px solid #27272a;
  background: #0f0f12;
  font-size: 12px;
  color: #a1a1aa;
}
.head,
.foot {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 6px 8px 6px 12px;
  flex-shrink: 0;
}
.head {
  border-bottom: 1px solid #27272a;
}
.foot {
  border-top: 1px solid #27272a;
  padding-left: 8px;
}
.title {
  font-weight: 600;
  color: #d4d4d8;
}
.shared {
  display: inline-flex;
  color: #52525b;
}
.grow {
  flex: 1;
}
.empty {
  padding: 12px;
  color: #52525b;
  font-style: italic;
}
.body {
  flex: 1;
  overflow-y: auto;
  padding: 4px 12px 10px;
}
section {
  margin-top: 10px;
}
h3 {
  font-size: 10px;
  font-weight: 600;
  letter-spacing: 0.06em;
  text-transform: uppercase;
  color: #71717a;
  margin-bottom: 4px;
}
.row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  padding: 3px 0;
}
.row.col {
  flex-direction: column;
  align-items: stretch;
  gap: 2px;
}
.lbl {
  display: flex;
  align-items: center;
  gap: 5px;
}
.val {
  margin-left: auto;
  font-family: ui-monospace, monospace;
  font-size: 11px;
  color: #d4d4d8;
}
.dirty {
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: #f59e0b;
}
.state {
  width: 6px;
  height: 6px;
  border-radius: 50%;
}
.state.on {
  background: #38bdf8;
}
.state.off {
  background: #52525b;
}
.warn {
  display: inline-flex;
  color: #f59e0b;
}
input[type='range'] {
  width: 100%;
  accent-color: #f59e0b;
}
input[type='checkbox'] {
  accent-color: #f59e0b;
}
.text {
  background: #18181b;
  border: 1px solid #3f3f46;
  border-radius: 5px;
  padding: 3px 6px;
  font-family: ui-monospace, monospace;
  font-size: 11px;
  color: #e4e4e7;
}
.text:focus {
  outline: none;
  border-color: #f59e0b88;
}
.slider {
  position: relative;
  display: block;
}
.tick {
  position: absolute;
  top: -3px;
  width: 2px;
  height: 7px;
  margin-left: -1px;
  border-radius: 1px;
  pointer-events: none;
}
.tick.me {
  background: #38bdf8;
}
.tick.other {
  background: #fb7185;
}
.icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 24px;
  height: 24px;
  border-radius: 6px;
  color: #a1a1aa;
}
.icon:hover:not(:disabled) {
  color: #e4e4e7;
  background: #27272a;
}
.icon:disabled {
  opacity: 0.35;
}
.icon.save.active {
  color: #f59e0b;
}
.spin {
  animation: spin 0.8s linear infinite;
}
@keyframes spin {
  to {
    transform: rotate(360deg);
  }
}
</style>
