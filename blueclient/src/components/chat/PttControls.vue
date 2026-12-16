<script setup lang="ts">
import { computed } from 'vue'
import {
  AudioLines,
  Hand,
  ListPlus,
  Loader2,
  Mic,
  Pause,
  Play,
  SendHorizonal,
  Square,
  Volume2,
  VolumeX,
  X,
} from 'lucide-vue-next'
import { storeToRefs } from 'pinia'
import IconButton from '../ui/IconButton.vue'
import { useSpeech } from '../../composables/useSpeech'
import {
  handsFreePauseCause,
  handsFreePaused,
} from '../../services/handsFreePause'
import { useTakeStore } from '../../stores/take'
import { useChatStore } from '../../stores/chat'
import { useSettingsStore } from '../../stores/settings'

/** The push-to-talk cluster shared by the hybrid and PTT-only
 * layouts. `size`: compact = fixed square beside the composer field
 * (hybrid); small = one-row bar; large = the big button. */
const props = withDefaults(
  defineProps<{ size?: 'compact' | 'small' | 'large' }>(),
  { size: 'compact' }
)

const take = useTakeStore()
const rec = take.rec
const { transcribing } = storeToRefs(take)
const speech = useSpeech()
const chat = useChatStore()
const settings = useSettingsStore()

/** Pause for the hands-free loop — the brake button. */
const paused = handsFreePaused
const pauseCause = handsFreePauseCause

/** Presses shorter than this (ms) keep the take open — a tap toggles,
 * a real hold records for the duration. */
const HOLD_MS = 250

const state = computed(() => {
  if (paused.value) return 'paused'
  if (rec.recording.value)
    return settings.handsFree ? 'listening' : 'recording'
  if (transcribing.value) return 'transcribing'
  if (chat.sending || chat.externalThinking) return 'responding'
  if (speech.speakingId.value != null) return 'speaking'
  return 'idle'
})

/** A turn is running in this conversation — a take sent now queues. */
const busy = computed(() => chat.sending || chat.externalThinking)

/** Role of the small button left of the talk button: queue a take
 * while the agent responds, cancel the take while recording, else
 * nothing (ghost). */
const secondary = computed<'queue' | 'cancel' | null>(() => {
  if (state.value === 'recording' || state.value === 'listening')
    return 'cancel'
  if (state.value === 'responding') return 'queue'
  return null
})

const secondaryTip = computed(() => {
  switch (secondary.value) {
    case 'cancel':
      return 'Cancel take — discard the recording, nothing is transcribed or sent'
    case 'queue':
      return 'Queue voice message — record now, sent when the running turn finishes'
    default:
      return 'Queue / cancel — available while the agent responds or a take records'
  }
})

const label = computed(() => {
  switch (state.value) {
    case 'paused':
      return pauseCause.value === 'auto-silence'
        ? 'Paused (silent takes) — tap to resume hands-free'
        : 'Paused — tap to resume hands-free'
    case 'recording':
      return busy.value
        ? `Recording — tap to queue · ${rec.seconds.value}s`
        : `Recording — tap to send · ${rec.seconds.value}s`
    case 'listening':
      return settings.vad
        ? `Listening… · ${rec.seconds.value}s`
        : busy.value
          ? `Listening — tap to queue · ${rec.seconds.value}s`
          : `Listening — tap to send · ${rec.seconds.value}s`
    case 'transcribing':
      return 'Transcribing…'
    case 'responding':
      return 'Agent responding — tap to interrupt'
    case 'speaking':
      return 'Speaking — tap to interrupt'
    default:
      return settings.handsFree
        ? 'Tap to start hands-free'
        : 'Tap to talk'
  }
})

const icon = computed(() => {
  switch (state.value) {
    case 'paused':
      return Square
    case 'recording':
      return SendHorizonal
    case 'listening':
      return AudioLines
    case 'transcribing':
      return Loader2
    case 'responding':
      return Square
    case 'speaking':
      return Volume2
    default:
      return Mic
  }
})

const primaryClass = computed(() => {
  if (props.size === 'large') return 'h-28 min-w-24 flex-1'
  if (props.size === 'small') return 'h-11 min-w-20 flex-1'
  return 'h-11 w-14 shrink-0'
})

const secondaryClass = computed(() =>
  props.size === 'large' ? 'h-28 w-20' : 'h-11 w-12'
)

// -- Push-to-talk ------------------------------------------------------
// Hold semantics on the primary button: pointerdown starts (or
// decides) the action, pointerup finishes a take that was held or
// already recording. A quick tap stays a toggle — press to record,
// press again to send — so click-driven flows (keyboard, tests)
// behave exactly like before.

let downAt = 0
/** This press opened the take — a long hold ends it on release. */
let holdTake = false
/** The press landed on a running take — release sends it. */
let releaseEnds = false

function onPointerDown(e: PointerEvent) {
  if (e.button !== 0) return
  ;(e.currentTarget as HTMLElement).setPointerCapture?.(e.pointerId)
  downAt = performance.now()
  holdTake = false
  releaseEnds = rec.recording.value
  if (releaseEnds) return
  // A tap on the brake resumes the loop like any other tap.
  if (paused.value) {
    void take.resumeLoop()
    return
  }
  if (transcribing.value) return
  // Barge-in: a press during speech only silences TTS.
  if (speech.speakingId.value != null) {
    speech.stop()
    return
  }
  // Interrupt: a press mid-turn stops the in-flight secretary turn.
  if (busy.value) {
    void chat.interrupt()
    return
  }
  holdTake = true
  void take.startRec()
}

function onPointerUp() {
  if (releaseEnds) {
    releaseEnds = false
    if (rec.recording.value) void take.finishTake()
    return
  }
  if (
    holdTake &&
    performance.now() - downAt >= HOLD_MS &&
    rec.recording.value
  ) {
    void take.finishTake()
  }
  holdTake = false
}

function onClick(e: MouseEvent) {
  // Keyboard/AT activation (detail 0) — pointer clicks are already
  // handled by the down/up handlers above.
  if (e.detail !== 0) return
  void tap()
}

/** Keyboard-toggle equivalent of a tap: the whole state machine in
 * one step (resume / send / interrupt / start). */
async function tap() {
  if (paused.value) {
    await take.resumeLoop()
    return
  }
  if (rec.recording.value) {
    await take.finishTake()
    return
  }
  if (transcribing.value) return
  if (speech.speakingId.value != null) {
    speech.stop()
    return
  }
  if (busy.value) {
    void chat.interrupt()
    return
  }
  await take.startRec()
}

/** Small left button: queue (start a take mid-turn) or cancel. */
async function tapSecondary() {
  if (secondary.value === 'cancel') {
    take.cancel()
    take.scheduleLoop()
  } else if (secondary.value === 'queue') {
    await take.startRec()
  }
}

function toggleHandsFree() {
  settings.handsFree = !settings.handsFree
}
</script>

<template>
  <IconButton
    :tip="
      settings.muted
        ? 'Muted — this client never reads replies aloud; tap to unmute'
        : 'Speaker on — replies are read aloud; tap to mute'
    "
    :active="!settings.muted"
    data-testid="speaker-toggle"
    @click="settings.muted = !settings.muted"
  >
    <component :is="settings.muted ? VolumeX : Volume2" class="h-4 w-4" />
  </IconButton>
  <IconButton
    :tip="`Hands-free loop — ${
      settings.handsFree ? 'on (mic reopens after each reply)' : 'off'
    }`"
    :active="settings.handsFree"
    @click="toggleHandsFree"
  >
    <Hand class="h-4 w-4" />
  </IconButton>
  <IconButton
    v-if="settings.handsFree"
    :tip="
      paused
        ? 'Resume hands-free — reopen the mic and clear the persisted pause'
        : 'Pause hands-free — stop the loop; survives a page reload'
    "
    :active="paused"
    :aria-label="paused ? 'Resume hands-free' : 'Pause hands-free'"
    @click="take.togglePause()"
  >
    <component :is="paused ? Play : Pause" class="h-4 w-4" />
  </IconButton>
  <button
    class="flex shrink-0 flex-col items-center justify-center gap-1 rounded-xl border transition-colors"
    :class="[
      secondaryClass,
      {
        'border-zinc-600 bg-zinc-900 hover:border-zinc-400 hover:bg-zinc-800':
          secondary === 'cancel',
        'border-sky-500/40 bg-sky-950/40 hover:border-sky-400/70 hover:bg-sky-900/40':
          secondary === 'queue',
        'pointer-events-none border-zinc-800/60 bg-zinc-900/30 opacity-40':
          secondary === null,
      },
    ]"
    :title="secondaryTip"
    :disabled="secondary === null"
    data-testid="voice-secondary"
    @click="tapSecondary"
  >
    <component
      :is="secondary === 'cancel' ? X : ListPlus"
      class="h-5 w-5"
      :class="
        secondary === 'cancel'
          ? 'text-zinc-300'
          : secondary === 'queue'
            ? 'text-sky-400'
            : 'text-zinc-600'
      "
    />
  </button>
  <button
    class="flex flex-col items-center justify-center gap-1 rounded-2xl border transition-colors"
    :class="[
      primaryClass,
      {
        'border-zinc-800 bg-zinc-900 hover:border-sky-500/50 hover:bg-zinc-800':
          state === 'idle',
        'animate-pulse border-red-500/60 bg-red-950/60':
          state === 'recording' || state === 'listening',
        'border-zinc-800 bg-zinc-900': state === 'transcribing',
        'border-amber-500/40 bg-amber-950/40 hover:bg-amber-900/40':
          state === 'responding',
        'border-emerald-500/40 bg-emerald-950/40': state === 'speaking',
        'border-zinc-700 bg-zinc-900/60': state === 'paused',
      },
    ]"
    :title="label"
    data-testid="voice-primary"
    @pointerdown="onPointerDown"
    @pointerup="onPointerUp"
    @pointercancel="onPointerUp"
    @click="onClick"
  >
    <component
      :is="icon"
      class="h-5 w-5"
      :class="[
        size === 'large' && 'h-8 w-8',
        state === 'recording' || state === 'listening'
          ? 'text-red-400'
          : state === 'speaking'
            ? 'text-emerald-400'
            : state === 'responding'
              ? 'text-amber-400'
              : 'text-sky-400',
        state === 'transcribing' && 'animate-spin',
      ]"
    />
    <span
      v-if="size !== 'compact'"
      class="text-zinc-300"
      :class="size === 'large' ? 'text-sm' : 'text-xs'"
      >{{ label }}</span
    >
    <span
      v-else-if="rec.recording.value"
      class="text-[9px] tabular-nums text-red-400"
      >{{ rec.seconds }}s</span
    >
    <div
      v-if="rec.recording.value && size === 'large'"
      class="h-1 w-2/3 overflow-hidden rounded-full bg-zinc-800"
    >
      <div
        class="h-full rounded-full bg-red-400 transition-[width] duration-75"
        :style="{ width: `${Math.round(rec.level.value * 100)}%` }"
      />
    </div>
  </button>
</template>
