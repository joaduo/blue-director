import { computed, ref, watch } from 'vue'
import { useSettingsStore } from '../stores/settings'
import { cleanForSpeech } from '../services/speechText'

const SAMPLES: Record<string, string> = {
  es: 'Hola, soy tu secretaria.',
  en: 'Hello, I am your secretary.',
  pt: 'Olá, sou a sua secretária.',
  fr: 'Bonjour, je suis votre secrétaire.',
  de: 'Hallo, ich bin deine Sekretärin.',
  it: 'Ciao, sono la tua segretaria.',
  ca: 'Hola, sóc la teva secretària.',
}

// Module-level singleton: voices/speakingId must be shared across every
// component using the composable (a single onvoiceschanged handler).
const supported = 'speechSynthesis' in window
const voices = ref<SpeechSynthesisVoice[]>([])

/** Android voices report Java-locale tags (`es_US`, `bs_BA_#Cyrl`)
 * — normalize before splitting on the first subtag. */
const normLang = (tag: string) => tag.replace(/_/g, '-')
/** A reply `lang` or voice tag reduced to its ISO-639-1-ish language
 * code; null for absent/`und` — nothing to match. */
const langCode = (lang?: string | null): string | null => {
  const c = normLang((lang ?? '').trim()).split('-')[0].toLowerCase()
  return c && c !== 'und' ? c : null
}
const voiceLang = (v: SpeechSynthesisVoice) => langCode(v.lang)
const speakingId = ref<number | null>(null)
/** Utterances queued by speakQueued that haven't finished yet; the
 * sentinel id -1 marks foreign (server-driven) speech — own-turn
 * queues pass their message id so the speaking bubble can highlight.
 * `queuedIds` holds the ids of the current batch so a drained queue
 * can tell a stale queued id from a fresh speak()/speakTurn() one. */
const FOREIGN_ID = -1
/** A speakQueued utterance the engine accepted but hasn't finished
 * — `started` tracks whether onstart ever fired, so a stranded one
 * (queued yet never played) is detectable. */
interface QueuedItem {
  id: number
  u: SpeechSynthesisUtterance
  started: boolean
}
const queue: QueuedItem[] = []
const queuedIds = new Set<number>()
/** Bumped whenever speech is canceled/replaced — late end/error
 * events of the cleared batch must not touch the new queue. */
let queueGen = 0

/** Chrome can strand a queued utterance: speak() accepts it yet
 * onstart never fires until a later call kicks the engine — the
 * stalled-tail bug. While a batch has nothing started and the
 * engine isn't speaking, resume() is the documented safe kick. */
const STALL_CHECK_MS = 1500

/** Speech gate: while a mic take records, nothing reaches the engine
 * (TTS would bleed into the open mic). `heldBatch` is the latest
 * speak()/speakTurn()/preview() call — latest wins, like the cancel
 * they do when ungated; `heldQueue` holds speakQueued() chunks made
 * after it. `release()` replays both in order. */
let held = false
let heldBatch: (() => void) | null = null
let heldQueue: { text: string; lang?: string; id: number }[] = []
let stallTimer: ReturnType<typeof setTimeout> | null = null
/** One-time wiring of the client-mute watcher (below). */
let muteWired = false
let migrateWired = false

function armStallCheck() {
  if (!supported || stallTimer != null) return
  stallTimer = setTimeout(onStallCheck, STALL_CHECK_MS)
}

function onStallCheck() {
  stallTimer = null
  if (!queue.length || queue.some((q) => q.started)) return
  if (speechSynthesis.speaking) {
    // Foreign speech is ahead of our items — check again later.
    armStallCheck()
    return
  }
  console.info('[speech] queued utterance never started — resume() kick')
  speechSynthesis.resume()
  armStallCheck()
}

function loadVoices() {
  if (supported) voices.value = speechSynthesis.getVoices()
}
if (supported) {
  loadVoices()
  speechSynthesis.onvoiceschanged = loadVoices
  // Chrome can hold queued utterances while the tab is hidden —
  // nudge the engine when focus returns so tails aren't stranded.
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) speechSynthesis.resume()
  })
}

/** Web Speech API (speechSynthesis) wrapper — browser TTS for agent
 * replies. Every utterance text (speak/speakTurn/speakQueued) goes
 * through `cleanForSpeech` so markdown symbols aren't read aloud. iOS needs a user gesture before audio plays; the first
 * explicit tap on a speak button provides it. */
export function useSpeech() {
  const settings = useSettingsStore()

  // Muting silences immediately: drop whatever is playing, queued
  // or held behind the mic gate. Wired once — the composable's
  // state is module-level, so every caller shares the watcher.
  if (!muteWired) {
    muteWired = true
    watch(
      () => settings.muted,
      (m) => {
        if (m) stop()
      }
    )
  }

  // The legacy single pick folds into the per-language map once the
  // voices list can name its language; a pick that never resolves
  // stays a global fallback so the choice isn't lost. Voices arrive
  // late on some engines, so the fold retries on every list change.
  if (!migrateWired) {
    migrateWired = true
    watch(
      voices,
      () => {
        const uri = settings.voiceURI
        const v = uri ? voices.value.find((v) => v.voiceURI === uri) : null
        const code = v ? voiceLang(v) : null
        if (v && code) settings.setVoiceFor(code, v.voiceURI)
      },
      { immediate: true }
    )
  }

  /** The picked voice for a reply language: its per-language map
   * entry, or the unmigrated legacy pick (still global until it
   * folds into the map). */
  function mappedVoice(lang?: string | null): SpeechSynthesisVoice | null {
    const code = langCode(lang)
    const uri =
      (code ? settings.voiceMap[code] : undefined) ?? settings.voiceURI
    return uri
      ? (voices.value.find((v) => v.voiceURI === uri) ?? null)
      : null
  }

  /** ISO-639-1 hint for /transcribe: the settings pick — 'none' →
   * null (Whisper auto-detects), 'tts' → the voice the device
   * language maps to, else the explicit code. */
  const sttLangHint = computed(() => {
    const pick = settings.sttLangHint
    if (pick === 'tts') {
      const v = mappedVoice(navigator.language)
      return v ? voiceLang(v) : null
    }
    return pick === 'none' ? null : pick
  })

  /** The voice a reply in [lang] speaks with: the mapped pick, else
   * automatic — the first OFFLINE voice of that language, else the
   * engine's own ordering, else null (engine default). */
  function pickVoice(lang?: string): SpeechSynthesisVoice | null {
    const named = mappedVoice(lang)
    if (named) return named
    const code = langCode(lang)
    if (!code) return null
    const candidates = voices.value.filter((v) => voiceLang(v) === code)
    return candidates.find((v) => v.localService) ?? candidates[0] ?? null
  }

  function speak(id: number, text: string, lang?: string) {
    if (!supported) return
    if (held) {
      heldBatch = () => speak(id, text, lang)
      heldQueue = []
      return
    }
    text = cleanForSpeech(text)
    speechSynthesis.cancel()
    queue.length = 0
    queuedIds.clear()
    queueGen++
    if (!text) {
      speakingId.value = null
      return
    }
    const u = new SpeechSynthesisUtterance(text)
    u.rate = settings.speechRate
    const v = pickVoice(lang)
    if (v) {
      u.voice = v
      u.lang = v.lang
    } else if (lang) {
      u.lang = lang
    }
    u.onend = () => {
      if (speakingId.value === id) speakingId.value = null
    }
    speakingId.value = id
    speechSynthesis.speak(u)
  }

  /** Speak a whole turn's messages back-to-back — one queued
   * utterance per message, no canceling between them. `speakingId`
   * tracks the message in flight and clears only when the queue
   * empties, so the hands-free watcher sees "done" at turn end. */
  function speakTurn(
    items: { id: number; text: string; lang?: string }[]
  ) {
    if (!supported) return
    if (held) {
      heldBatch = () => speakTurn(items)
      heldQueue = []
      return
    }
    items = items
      .map((item) => ({ ...item, text: cleanForSpeech(item.text) }))
      .filter((item) => item.text)
    if (!items.length) return
    speechSynthesis.cancel()
    queue.length = 0
    queuedIds.clear()
    queueGen++
    const ids = new Set(items.map((item) => item.id))
    let pending = items.length
    const done = () => {
      if (--pending > 0) return
      pending = 0
      const cur = speakingId.value
      if (cur != null && ids.has(cur)) speakingId.value = null
    }
    for (const item of items) {
      const u = new SpeechSynthesisUtterance(item.text)
      u.rate = settings.speechRate
      const v = pickVoice(item.lang)
      if (v) {
        u.voice = v
        u.lang = v.lang
      } else if (item.lang) {
        u.lang = item.lang
      }
      u.onstart = () => {
        speakingId.value = item.id
      }
      u.onend = done
      u.onerror = done
      speechSynthesis.speak(u)
    }
    speakingId.value = items[0].id
  }

  /** Queue a chunk without canceling prior speech — renderer chunks
   * from SpeechChunker (id defaults to FOREIGN_ID) or own-turn
   * per-message speech (pass the bubble's id). Utterances play
   * back-to-back; `speakingId` tracks the queued item in flight and
   * clears only when the queue drains, so the hands-free watcher
   * sees "done" once the whole batch finished. */
  function speakQueued(text: string, lang?: string, id = FOREIGN_ID) {
    if (!supported || settings.muted) return
    if (held) {
      heldQueue.push({ text, lang, id })
      return
    }
    text = cleanForSpeech(text)
    if (!text) return // pure markup (a rule, an empty fence) — nothing to say
    const u = new SpeechSynthesisUtterance(text)
    u.rate = settings.speechRate
    const v = pickVoice(lang)
    if (v) {
      u.voice = v
      u.lang = v.lang
    } else if (lang) {
      u.lang = lang
    }
    const item: QueuedItem = { id, u, started: false }
    queue.push(item)
    queuedIds.add(id)
    // Mark the queue as live right away (utterances start async) —
    // but don't steal the indicator from a speak()/speakTurn() item.
    const cur = speakingId.value
    if (cur == null) speakingId.value = id
    const gen = queueGen
    u.onstart = () => {
      item.started = true
      // Everything enqueued before this item is over — heal end
      // events the engine dropped so the batch still drains.
      const i = queue.indexOf(item)
      if (i > 0) queue.splice(0, i)
      if (gen === queueGen && queuedIds.has(id)) speakingId.value = id
    }
    const done = () => {
      if (gen !== queueGen) return // stale: batch was canceled
      const i = queue.indexOf(item)
      if (i >= 0) queue.splice(i, 1)
      if (queue.length) {
        armStallCheck() // the next item must start promptly
        return
      }
      const last = speakingId.value
      if (last != null && queuedIds.has(last)) speakingId.value = null
      queuedIds.clear()
    }
    u.onend = done
    u.onerror = done
    speechSynthesis.speak(u)
    // A fresh enqueue is the moment Chrome strands an utterance —
    // resume() is a no-op on a healthy engine, a kick on a stalled one.
    speechSynthesis.resume()
    armStallCheck()
  }

  /** A message boundary landed after its chunks already queued —
   * restamp the utterances the engine hasn't started yet (it reads
   * voice/lang when it picks them up) and their mic-gated copies
   * with the message's detected language. */
  function retag(id: number, lang?: string) {
    if (!langCode(lang)) return
    const v = pickVoice(lang)
    for (const item of queue) {
      if (item.id !== id || item.started) continue
      if (v) {
        item.u.voice = v
        item.u.lang = v.lang
      } else {
        item.u.voice = null
        item.u.lang = lang ?? ''
      }
    }
    for (const c of heldQueue) if (c.id === id) c.lang = lang
  }

  function preview(v: SpeechSynthesisVoice) {
    if (!supported) return
    if (held) {
      heldBatch = () => preview(v)
      heldQueue = []
      return
    }
    speechSynthesis.cancel()
    queue.length = 0
    queuedIds.clear()
    queueGen++
    const lang = v.lang.split('-')[0]
    const u = new SpeechSynthesisUtterance(
      SAMPLES[lang] ?? SAMPLES.en
    )
    u.rate = settings.speechRate
    u.voice = v
    u.lang = v.lang
    speakingId.value = null
    speechSynthesis.speak(u)
  }

  function stop() {
    if (!supported) return
    heldBatch = null
    heldQueue = []
    if (held) return // the gate already silenced the engine
    speechSynthesis.cancel()
    queue.length = 0
    queuedIds.clear()
    queueGen++
    speakingId.value = null
  }

  /** Engage the speech gate (a mic take started): cut whatever is
   * playing so it can't bleed into the take, and hold every later
   * speech call until `release()`. */
  function hold() {
    if (!supported || held) return
    stop()
    held = true
  }

  /** Disengage the gate (the take ended): play what was held — the
   * latest speak/speakTurn batch, then queued chunks. */
  function release() {
    if (!held) return
    held = false
    const batch = heldBatch
    const chunks = heldQueue
    heldBatch = null
    heldQueue = []
    batch?.()
    for (const c of chunks) speakQueued(c.text, c.lang, c.id)
  }

  /** Anything playing or held behind the gate — callers that "stop
   * only when something is playing" (idle cancel can stall Chrome)
   * must also drop held speech, which keeps `speakingId` null. */
  function busy(): boolean {
    return (
      speakingId.value != null ||
      (held && (heldBatch != null || heldQueue.length > 0))
    )
  }

  return {
    supported,
    speakingId,
    voices,
    sttLangHint,
    pickVoice,
    speak,
    speakTurn,
    speakQueued,
    retag,
    preview,
    stop,
    hold,
    release,
    busy,
  }
}
