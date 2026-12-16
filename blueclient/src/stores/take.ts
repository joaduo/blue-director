import { defineStore } from 'pinia'
import { computed, markRaw, ref, watch } from 'vue'
import type { VadOptions } from '../composables/useMicRecorder'
import { useMicRecorder } from '../composables/useMicRecorder'
import { useSpeech } from '../composables/useSpeech'
import { useTurn } from '../composables/useTurn'
import { voice } from '../services/api'
import {
  handsFreePaused,
  pauseHandsFree,
  resumeHandsFree,
} from '../services/handsFreePause'
import { busClientId } from '../services/ws'
import { useChatStore } from './chat'
import { useLiveStore } from './live'
import { useSettingsStore } from './settings'
import { useUiStore } from './ui'
import { useVoiceTakesStore } from './voiceTakes'

const STOP_WORDS = new Set(['stop', 'parar'])

function normalizeStopWord(text: string): string {
  return text.toLowerCase().replace(/[\p{P}\p{Zs}]+/gu, '')
}

export type TakeOutcome =
  | 'sent'
  | 'dictated'
  | 'silent'
  | 'stopped'
  | 'noop'

/** Shared send-style take lifecycle (record → transcribe → send →
 * speak): a single `useMicRecorder` instance consumed by
 * `PttControls`, `MicButton` and the `voice.button_press` bus
 * handler, so a physical button press behaves like a remote tap. */
export const useTakeStore = defineStore('take', () => {
  // markRaw keeps the composable's refs intact — Pinia's reactive
  // state would otherwise unwrap rec.recording/seconds/etc.
  const rec = markRaw(useMicRecorder())
  const speech = useSpeech()
  const chat = useChatStore()
  const live = useLiveStore()
  const settings = useSettingsStore()
  const ui = useUiStore()
  const sentTakes = useVoiceTakesStore()
  const { sendAndMaybeSpeak } = useTurn()
  /** Conversation refs with a transcribe in flight. The upload is
   * pinned to the conversation the take was stopped in, so the busy
   * flag the UI reads is scoped the same way — a long transcription
   * still uploading from another conversation must not block this
   * one's mic/send controls. */
  const transcribingRefs = ref(new Set<string | null>())
  /** A transcribe is in flight for the conversation on screen. */
  const transcribing = computed(() =>
    transcribingRefs.value.has(chat.conversationRef)
  )
  /** Transcripts queued for the composer by text-mode finishes that
   * ended outside the composer's own paths (a mode switch mid-take,
   * a hardware-button release). Each carries the conversation ref the
   * take was pinned to — a switch while the upload was in flight must
   * not reroute the dictation into the newly shown conversation's
   * draft. Composer drains it on each push and at mount — a take
   * outlives both mode components. */
  const pendingDictation = ref<{ text: string; ref: string | null }[]>([])
  /** Consecutive voiceless takes → the hands-free loop auto-pauses at
   * `autoPauseTakes`. */
  const silentStreak = ref(0)
  let loopTimer: ReturnType<typeof setTimeout> | null = null

  // Speech gate: no TTS while the mic is open (it would bleed into
  // the take). Driven by the recorder itself so every take path —
  // this store, MicButton's dictation, its cancel X — is covered;
  // sync so the gate flips with start/stop/cancel, before transcribe.
  watch(
    rec.recording,
    (on) => (on ? speech.hold() : speech.release()),
    { flush: 'sync' }
  )

  /** Recording is allowed while a turn runs: the take's transcript is
   * sent like any prompt, and the server queues it behind the turn. */
  async function start(vad: VadOptions = {}): Promise<boolean> {
    if (rec.recording.value || transcribing.value) return false
    const ok = await rec.start(
      { voiceRms: settings.silenceThreshold / 1000, ...vad },
      settings.inputDeviceId,
      {
        trim: settings.trimSilences
          ? { maxPauseMs: settings.trimPauseMs }
          : undefined,
        compress: settings.compressUpload,
        bitrateKbps: settings.uploadBitrateKbps,
      }
    )
    if (!ok) ui.toast('Microphone access denied', 'error')
    return ok
  }

  /** forceSpeak: button-initiated takes ask for the reply to be
   * spoken — callers gate it on the client mute. */
  async function stopAndSend(forceSpeak = false): Promise<TakeOutcome> {
    if (!rec.recording.value) return 'noop'
    // The conversation the take was dictated into — captured before
    // any await so a switch while the upload is in flight can't
    // reroute the transcript. Hands-free takes need it client-side
    // anyway (the stop word, the local silence accounting) and keep
    // the sync path — the same split Blue Smart makes; both paths pin
    // the prompt to `ref`.
    const ref = chat.conversationRef
    const handsFree = settings.handsFree
    const blob = await rec.stop()
    if (!blob) return 'noop'
    if (!rec.voiced.value) {
      ui.toast('Silence — nothing sent')
      return 'silent'
    }
    transcribingRefs.value.add(ref)
    try {
      const res = handsFree
        ? await voice.transcribe(blob, speech.sttLangHint.value)
        : await voice.forwardTake(blob, {
            clientId: busClientId,
            language: speech.sttLangHint.value,
            conversation: ref,
            origin: 'web-mic',
          })
      if (res.forwarded) {
        // 202: the server minted the turn and runs STT + dispatch
        // itself. Track it as an own turn (no optimistic bubble — the
        // transcript renders when its `user_message` lands) and
        // record the conversation it was pinned to.
        chat.trackForwardedTurn(res.turn_id, {
          speak: forceSpeak || settings.autoSpeak,
        })
        const pinned = res.ref ?? ref
        sentTakes.track(res.turn_id, { ref: pinned, origin: 'web-mic' })
        live.log('voice', `take ${res.turn_id} → ${pinned ?? '?'}`)
        return 'sent'
      }
      // Passed the local threshold, but the server's VAD gate heard
      // no speech — a silence take for hands-free accounting too.
      if (res.speech_detected === false) {
        ui.toast('Silence — nothing sent')
        return 'silent'
      }
      const text = res.transcript.trim()
      if (handsFree && STOP_WORDS.has(normalizeStopWord(text))) {
        settings.handsFree = false
        ui.toast('Hands-free stopped')
        return 'stopped'
      }
      if (text) await sendAndMaybeSpeak(text, 'web-mic', forceSpeak, ref)
      return 'sent'
    } catch (e) {
      ui.toast(`Transcribe failed: ${e}`, 'error')
      return 'noop'
    } finally {
      transcribingRefs.value.delete(ref)
    }
  }

  /** Stop the take and transcribe it (no send) — shared by every
   * text-mode end: the routed finish below and MicButton's own
   * stop. Any no-speech gate collapses to 'silent'. */
  async function stopAndTranscribe(): Promise<
    | { kind: 'text'; text: string; ref: string | null }
    | { kind: 'silent' }
    | { kind: 'noop' }
  > {
    if (!rec.recording.value) return { kind: 'noop' }
    const ref = chat.conversationRef
    const blob = await rec.stop()
    if (!blob) return { kind: 'noop' }
    if (!rec.voiced.value) return { kind: 'silent' }
    transcribingRefs.value.add(ref)
    try {
      const res = await voice.transcribe(blob, speech.sttLangHint.value)
      if (res.speech_detected === false) return { kind: 'silent' }
      return { kind: 'text', text: res.transcript, ref }
    } catch (e) {
      ui.toast(`Transcribe failed: ${e}`, 'error')
      return { kind: 'noop' }
    } finally {
      transcribingRefs.value.delete(ref)
    }
  }

  /** Text-mode finish: the transcript is dictation — queued for the
   * composer's caret insert, or sent on the spot when autoSendMic is
   * set (same rule as a take ended from MicButton). */
  async function dictate(): Promise<TakeOutcome> {
    const r = await stopAndTranscribe()
    if (r.kind === 'silent') {
      ui.toast('Silence — nothing sent')
      return 'silent'
    }
    if (r.kind !== 'text') return 'noop'
    const text = r.text.trim()
    if (!text) return 'noop'
    if (settings.autoSendMic) {
      await sendAndMaybeSpeak(text, 'web-mic', false, r.ref)
      return 'sent'
    }
    pendingDictation.value.push({ text, ref: r.ref })
    return 'dictated'
  }

  /** Routed take end — the single decision point for cross-mode
   * takes: the mode active when the take ENDS owns the transcript
   * (voice → send as a voice take; text → dictation). Read before
   * any await so a switch during the upload can't reroute it. */
  async function finish(forceSpeak = false): Promise<TakeOutcome> {
    return settings.voiceMode ? stopAndSend(forceSpeak) : dictate()
  }

  /** Pop every transcript queued for the composer. */
  function consumeDictation(): { text: string; ref: string | null }[] {
    return pendingDictation.value.splice(0)
  }

  /** Throw the take away — nothing is transcribed or sent. */
  function cancel(): boolean {
    if (!rec.recording.value) return false
    rec.cancel()
    return true
  }

  // -- Hands-free loop -------------------------------------------------
  // The loop lives here (not in a component) so a mode switch can't
  // kill its timer — modes only render these controls.

  function countSilentTake() {
    silentStreak.value++
    if (
      settings.handsFree &&
      settings.autoPauseTakes > 0 &&
      silentStreak.value >= settings.autoPauseTakes
    ) {
      pauseHandsFree('auto-silence')
    }
  }

  const vadOpts = (): VadOptions => ({
    silenceMs: settings.vadSilenceMs,
    onSilence: () => void finishTake(),
    onNoSpeech: () => void discardTake(),
    noSpeechTimeoutMs: settings.noSpeechTimeoutMs,
  })

  /** Hands-free/PTT take start — the persisted brake wins. VAD is a
   * hands-free sub-option: without it only the button ends the take
   * and the mic stays open waiting for the tap. The voice threshold
   * always applies — it feeds the `voiced` silence filter. */
  async function startRec() {
    if (handsFreePaused.value) return
    const useVad = settings.handsFree && settings.vad
    await start(useVad ? vadOpts() : {})
  }

  /** Take end from the UI: the routed finish plus the streak
   * accounting and loop re-arm (mode-agnostic). */
  async function finishTake() {
    const outcome = await finish()
    if (outcome === 'silent') countSilentTake()
    else if (outcome === 'sent' || outcome === 'dictated')
      silentStreak.value = 0
    scheduleLoop()
  }

  function discardTake() {
    cancel()
    ui.toast('No speech detected')
    countSilentTake()
    scheduleLoop()
  }

  /** Hands-free: reopen the mic once the reply finished speaking (or
   * right away when nothing got spoken). */
  function scheduleLoop() {
    if (
      settings.handsFree &&
      settings.voiceMode &&
      !handsFreePaused.value &&
      speech.speakingId.value == null &&
      !rec.recording.value &&
      !chat.sending &&
      !transcribing.value
    ) {
      loopTimer = setTimeout(() => void startRec(), 400)
    }
  }

  function clearLoopTimer() {
    if (loopTimer) clearTimeout(loopTimer)
    loopTimer = null
  }

  /** Resume the loop — every resume path clears the persisted brake
   * and the silence streak, then reopens the mic. */
  async function resumeLoop() {
    resumeHandsFree()
    silentStreak.value = 0
    await startRec()
  }

  /** The brake button: pause discards the take in flight; resume
   * reopens the mic. */
  function togglePause() {
    if (!handsFreePaused.value) {
      pauseHandsFree('manual')
      clearLoopTimer()
      cancel()
    } else {
      void resumeLoop()
    }
  }

  // Reply finished speaking → reopen the mic in hands-free.
  watch(
    () => speech.speakingId.value,
    (id, prev) => {
      if (prev != null && id == null) scheduleLoop()
    }
  )

  // A turn that produced no speech (rejected assign, error, interrupt,
  // dropped link) never moves speakingId — re-arm the loop when the
  // secretary's reply edge clears instead of wedging hands-free.
  watch(
    () => chat.sending || chat.externalThinking,
    (busy, prev) => {
      if (prev && !busy) scheduleLoop()
    }
  )

  // Entering a voice-capable mode with hands-free armed starts
  // listening (what the old voice panel did on mount); text mode
  // clears a pending reopen. A take already open survives — only the
  // timer dies.
  watch(
    () => settings.inputMode,
    (mode) => {
      clearLoopTimer()
      if (mode !== 'text' && settings.handsFree && !handsFreePaused.value)
        loopTimer = setTimeout(() => void startRec(), 300)
    },
    { immediate: true }
  )

  // Enabling hands-free while idle arms the loop right away (the old
  // Hand toggle did it inline); disabling it clears a pending reopen.
  watch(
    () => settings.handsFree,
    (on) => {
      clearLoopTimer()
      if (!on) return
      resumeHandsFree()
      silentStreak.value = 0
      if (settings.inputMode === 'text') return
      const idle =
        !rec.recording.value &&
        !transcribing.value &&
        !chat.sending &&
        !chat.externalThinking &&
        speech.speakingId.value == null
      if (idle) void startRec()
    }
  )

  // Remote button actions (`voice.button_press` bus events). The
  // mute never blocks the take — it records and sends normally —
  // but the reply is not read aloud.
  function press() {
    void start()
  }

  function release() {
    void finish(!settings.muted)
  }

  function toggle() {
    if (speech.speakingId.value != null) {
      speech.stop()
      return
    }
    // Mid-turn the take is queued once sent (no interrupt here: the
    // physical button records, the UI's big button interrupts).
    if (transcribing.value) return
    if (rec.recording.value) void finish(!settings.muted)
    else void start()
  }

  function repeat() {
    if (settings.muted) return
    const last = [...chat.messages]
      .reverse()
      .find((m) => m.role === 'agent' && m.text && !m.error)
    if (last) speech.speak(last.id, last.text, last.lang)
  }

  return {
    rec,
    transcribing,
    pendingDictation,
    start,
    stopAndSend,
    stopAndTranscribe,
    finish,
    consumeDictation,
    cancel,
    startRec,
    finishTake,
    discardTake,
    scheduleLoop,
    resumeLoop,
    togglePause,
    press,
    release,
    toggle,
    repeat,
  }
})
