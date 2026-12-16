import { defineStore } from 'pinia'
import { busClientId, idAge } from '../services/ws'
import { SpeechChunker } from '../services/speechChunker'
import { useSpeech } from '../composables/useSpeech'
import { useSettingsStore } from './settings'
import { useChatStore } from './chat'
import { useConversationsStore } from './conversations'
import type { BusEvent } from '../types'

interface SpeechFragment {
  text: string
  bubbleId: number
  lang?: string
}

/** Per-turn renderer state — created when the server assigns a turn
 * to us and our policy allows it; chunks feed speechSynthesis. */
export interface SpeechTurn {
  chunker: SpeechChunker
  hasDeltas: boolean
  bubbleId?: number
  /** `lang` of the turn's last completed reply message — chunks
   * spoken before their own boundary lands inherit it (the boundary
   * is the first event that carries a message's detected language). */
  lang?: string
  /** speakLastOnly on: the last message's chunks — spoken at
   * turn end, discarded when a newer message starts. */
  last: SpeechFragment[]
  /** A message boundary landed — the next chunk opens a new `last`. */
  freshMsg: boolean
}

/** Speech events that arrived before the turn's speech_assign —
 * the assign decides for-us/not-for-us, so deltas and messages are
 * held raw and replayed into the SpeechTurn it creates. */
export interface PendingSpeech {
  events: (
    | { kind: 'delta'; text: string; bubbleId: number; lang?: string }
    | { kind: 'message'; text: string; bubbleId: number; lang?: string }
  )[]
  ended: boolean
  /** Its turn_end carried `interrupted` — pending speech is dropped,
   * not flushed. */
  interrupted: boolean
}

export type HeldSpeechEvent = PendingSpeech['events'][number]

export interface Assignment {
  target: string
  source: string
  sourceKind: string
}

/** A reply event's detected language (`und`/absent — nothing to
 * switch to). */
export function evLang(ev: BusEvent): string | undefined {
  return typeof ev.lang === 'string' && ev.lang !== 'und' ? ev.lang : undefined
}

/** Owns the speech side of the bus contract: which turns this client
 * renders aloud (assignments + speak policy), the per-turn chunker
 * state, and the events held for turns whose speech_assign hasn't
 * landed yet. */
export const useSpeechTurnsStore = defineStore('speechTurns', () => {
  /** turn_id → who speaks it (speech_assign / snapshot). */
  const assignments = new Map<string, Assignment>()
  /** Turns we saw start live (or open in the snapshot): only their
   * agent_chunks are rendered; other chunks are orphans. */
  const liveTurns = new Set<string>()
  /** turn_id → renderer state, or null once evaluated not-for-us. */
  const speechTurns = new Map<string, SpeechTurn | null>()
  /** turn_id → speech events held until a late speech_assign lands. */
  const pendingSpeech = new Map<string, PendingSpeech>()
  const MAX_PENDING_TURNS = 8
  /** Turn currently feeding the speech queue — a different turn's
   * first chunk barges it. */
  let spokenTurnId: string | null = null
  /** Turns the server queued before running them (`turn_queued`, or
   * still waiting in the hello_ack `queued` snapshot). Queueing is not
   * an interruption: a turn that ran out of a queue stays polite and
   * never preempts speech already playing. Cleared per turn in
   * `forgetTurn`. */
  const wasQueued = new Set<string>()

  const isLive = (turnId: string) => liveTurns.has(turnId)
  const noteTurn = (turnId: string) => liveTurns.add(turnId)
  const hasAssign = (turnId: string) => assignments.has(turnId)
  const noteQueued = (turnId: string) => wasQueued.add(turnId)
  const resetSpoken = () => {
    spokenTurnId = null
  }

  function clearTurns() {
    assignments.clear()
    liveTurns.clear()
    speechTurns.clear()
    pendingSpeech.clear()
    spokenTurnId = null
    wasQueued.clear()
  }

  /** Just switched to `ref`: turns still running there (started while
   * we looked elsewhere) stream into the view from now on. Their
   * speech_assign was dropped as foreign, so they start silent; a later
   * speech_assign (the server retargets automated turns when our focus
   * moves) re-decides. */
  function adoptOpenTurns(ref: string | null) {
    if (!ref) return
    const chat = useChatStore()
    for (const [turnId, r] of useConversationsStore().turnRefs) {
      if (r !== ref) continue
      liveTurns.add(turnId)
      if (!assignments.has(turnId)) {
        assignments.set(turnId, { target: 'none', source: '', sourceKind: 'user' })
      }
      chat.markThinking(turnId)
    }
  }

  /** Whether this client speaks the turn: the client mute silences
   * everything (any source, whoever asked); else the server chose
   * us and our policy allows the source — automated turns per the
   * "Speak automated replies" setting; our own turns when the user
   * asked for speech (and only the latest of them); a turn of
   * someone else assigned to us (the Mac button) always. */
  function allowed(turnId: string, a: Assignment): boolean {
    if (a.target !== busClientId) return false
    const settings = useSettingsStore()
    if (settings.muted) return false
    const chat = useChatStore()
    if (a.sourceKind === 'automation') return settings.speakAutomated
    if (a.source === busClientId) {
      return (
        (settings.autoSpeak || settings.voiceMode || chat.wantsSpeech(turnId)) &&
        chat.latestOwnTurn() === turnId
      )
    }
    return true
  }

  function speechFor(turnId: string): SpeechTurn | null {
    const cur = speechTurns.get(turnId)
    if (cur !== undefined) return cur
    const a = assignments.get(turnId)
    if (a === undefined) return null // assign hasn't landed yet
    const st = allowed(turnId, a)
      ? { chunker: new SpeechChunker(), hasDeltas: false, last: [], freshMsg: false }
      : null
    speechTurns.set(turnId, st)
    return st
  }

  /** Only user turns may preempt in-flight speech — automation, any
   * other kind, and turns that ran out of a conversation's queue
   * (`wasQueued`) queue politely behind and are read when their turn
   * comes. A polite turn never takes `spokenTurnId`: if it did,
   * the still-streaming owner would barge back (ping-pong). */
  function canBarge(turnId: string): boolean {
    return (
      !wasQueued.has(turnId) &&
      assignments.get(turnId)?.sourceKind === 'user'
    )
  }

  /** Route one speech chunk: speak now (all-messages mode) or hold
   * it for the turn's last message. */
  function speakChunk(turnId: string, st: SpeechTurn, chunk: string, bubbleId = st.bubbleId) {
    if (bubbleId == null) return
    if (st.freshMsg) {
      st.last = []
      st.freshMsg = false
    }
    const fragment = { text: chunk, bubbleId, lang: st.lang }
    st.last.push(fragment)
    if (!useSettingsStore().speakLastOnly) {
      if (spokenTurnId !== turnId && canBarge(turnId)) {
        // Barge-in: a user turn preempts — only cancel when
        // something is playing (idle cancel→speak can stall Chrome).
        const speech = useSpeech()
        if (speech.busy()) speech.stop()
        spokenTurnId = turnId
      }
      useSpeech().speakQueued(chunk, st.lang, bubbleId)
    }
  }

  function speakMessage(turnId: string, st: SpeechTurn, text: string, bubbleId: number, lang?: string) {
    st.bubbleId = bubbleId
    if (st.freshMsg) st.last = []
    // The message's boundary is the first event that names its
    // language — restamp its held fragments (speak-last) and its
    // queued-but-unstarted utterances; chunks already playing keep
    // the previous message's guess.
    if (lang) {
      st.lang = lang
      for (const f of st.last) f.lang = lang
      useSpeech().retag(bubbleId, lang)
    }
    if (!st.hasDeltas) {
      for (const c of st.chunker.feed(text)) speakChunk(turnId, st, c)
    }
    for (const c of st.chunker.flush()) speakChunk(turnId, st, c)
    st.hasDeltas = false
    st.freshMsg = true
  }

  function speakTurnEnd(turnId: string, st: SpeechTurn) {
    for (const c of st.chunker.flush()) speakChunk(turnId, st, c)
    if (useSettingsStore().speakLastOnly) {
      const speech = useSpeech()
      if (spokenTurnId !== turnId && canBarge(turnId)) {
        if (speech.busy()) speech.stop()
        spokenTurnId = turnId
      }
      for (const c of st.last) speech.speakQueued(c.text, c.lang, c.bubbleId)
    }
  }

  /** A live delta's speech side: restamp the voice, note the message
   * boundary and feed the chunker — shared by the agent_chunk handler
   * and the pending replay (a chunk that beat its assign). */
  function speechDelta(
    turnId: string,
    st: SpeechTurn,
    text: string,
    bubbleId: number,
    lang?: string
  ) {
    st.bubbleId = bubbleId
    if (lang) {
      st.lang = lang
      for (const f of st.last) f.lang = lang
      useSpeech().retag(bubbleId, lang)
    }
    if (st.freshMsg) {
      st.last = []
      st.freshMsg = false
    }
    if (text.length) st.hasDeltas = true
    for (const c of st.chunker.feed(text)) speakChunk(turnId, st, c, bubbleId)
  }

  /** Its stored echo already rendered and judged a message — drop any
   * replayed partial from the speech buffer so a later flush can't
   * speak it a second time (its own queued fragments — pushed while
   * freshMsg is set — are left alone). */
  function discardPartial(turnId: string, lang?: string) {
    const st = speechTurns.get(turnId)
    if (!st) return
    if (lang) st.lang = lang
    if (!st.freshMsg) {
      st.last = []
      st.freshMsg = true
    }
    st.chunker = new SpeechChunker()
    st.hasDeltas = false
  }

  /** Hold speech events until the turn's assign lands; bounded so
   * turns whose assign never comes can't grow the map forever. */
  function pendingFor(turnId: string): PendingSpeech {
    let p = pendingSpeech.get(turnId)
    if (!p) {
      if (pendingSpeech.size >= MAX_PENDING_TURNS) {
        pendingSpeech.delete(pendingSpeech.keys().next().value!)
      }
      p = { events: [], ended: false, interrupted: false }
      pendingSpeech.set(turnId, p)
    }
    return p
  }

  const holdEvent = (turnId: string, e: HeldSpeechEvent) =>
    pendingFor(turnId).events.push(e)

  /** A late assign resolves the turn: recreate its speech state and
   * replay the held events in order — deltas feed the chunker,
   * messages close it — then close it out if the turn already ended. */
  function replayPending(turnId: string, p: PendingSpeech) {
    const st = speechFor(turnId)
    if (!st) {
      if (p.ended) forgetTurn(turnId)
      return
    }
    for (const e of p.events) {
      if (e.kind === 'delta') {
        speechDelta(turnId, st, e.text, e.bubbleId, e.lang)
      } else {
        speakMessage(turnId, st, e.text, e.bubbleId, e.lang)
      }
    }
    if (p.ended) {
      // An interrupted turn stays silent — drop its pending speech.
      if (!p.interrupted) speakTurnEnd(turnId, st)
      forgetTurn(turnId)
    }
  }

  /** A live speech_assign lands for `turnId`: record who speaks it and
   * re-decide — a reassignment re-decides who speaks, and events that
   * beat the assign replay into the turn it creates. */
  function applyAssign(turnId: string, a: Assignment) {
    liveTurns.add(turnId)
    assignments.set(turnId, a)
    // A reassignment re-decides who speaks.
    speechTurns.delete(turnId)
    // Events that beat the assign replay into the turn it creates.
    const p = pendingSpeech.get(turnId)
    if (p) {
      pendingSpeech.delete(turnId)
      replayPending(turnId, p)
    }
  }

  /** The snapshot's open-turns list is authoritative — adopt the turn
   * and its assign without touching held events. */
  function adoptTurn(turnId: string, a: Assignment) {
    liveTurns.add(turnId)
    assignments.set(turnId, a)
  }

  /** A live turn_end: when the assign never landed keep the held
   * events — a late speech_assign still replays them; else flush the
   * turn's speech (unless interrupted — pending speech is dropped,
   * not flushed) and forget it. */
  function turnEnded(turnId: string, interrupted: boolean) {
    const p = pendingSpeech.get(turnId)
    if (p && !assignments.has(turnId)) {
      p.ended = true
      p.interrupted = interrupted
      liveTurns.delete(turnId)
      speechTurns.delete(turnId)
    } else {
      const st = speechFor(turnId)
      if (st && !interrupted) speakTurnEnd(turnId, st)
      forgetTurn(turnId)
    }
  }

  /** After a drop: apply what was stored meanwhile. Replies to our
   * own turn that was still open are spoken if fresh enough; nothing
   * else from REST is spoken. */
  async function catchUp() {
    const chat = useChatStore()
    const settings = useSettingsStore()
    const events = await chat.catchUp()
    for (const ev of events) {
      const turnId = ev.turn_id ? String(ev.turn_id) : null
      const ownOpen = turnId != null && chat.isOwnTurn(turnId) && chat.latestOwnTurn() === turnId
      const m = chat.apply(ev, false)
      if (
        ev.type === 'agent_message' &&
        ownOpen &&
        m &&
        !m.quiet &&
        idAge(ev.id) <= settings.speechCatchupTtlMin * 60
      ) {
        const st = speechFor(turnId!)
        if (st) speakMessage(turnId!, st, String(ev.text ?? ''), m.id, evLang(ev))
      }
      if (ev.type === 'turn_end' && turnId) {
        const st = speechTurns.get(turnId)
        // An interrupted turn stays silent — drop its pending speech.
        if (st && !ev.interrupted) speakTurnEnd(turnId, st)
        forgetTurn(turnId)
      }
    }
  }

  function forgetTurn(turnId: string) {
    assignments.delete(turnId)
    liveTurns.delete(turnId)
    speechTurns.delete(turnId)
    pendingSpeech.delete(turnId)
    wasQueued.delete(turnId)
  }

  return {
    isLive,
    noteTurn,
    hasAssign,
    noteQueued,
    resetSpoken,
    clearTurns,
    adoptOpenTurns,
    speechFor,
    speakMessage,
    speechDelta,
    discardPartial,
    holdEvent,
    applyAssign,
    adoptTurn,
    turnEnded,
    catchUp,
    forgetTurn,
  }
})
