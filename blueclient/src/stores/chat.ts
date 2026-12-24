import { defineStore } from 'pinia'
import { reactive, ref } from 'vue'
import { agent, type ModeConflict } from '../services/api'
import { EchoLedger, normText } from '../services/echoMatch'
import { busClientId, busSend, idMs } from '../services/ws'
import { useUiStore } from './ui'
import { useSpeech } from '../composables/useSpeech'
import type { BusEvent, ChatMsg, FileMention } from '../types'

/** Mirrors `bluedirector/directives.py` QUIET — the server strips it
 * and flags the echo `quiet: true`; the literal is dropped here only
 * as defense in depth against an older server leaking it. */
export const QUIET_TOKEN = '__QUIET__'

/** Quiet body of an agent message: `undefined` = not quiet, `null` =
 * bare sentinel (render nothing), else the text to show. */
function quietBody(text: string, flagged: boolean): string | null | undefined {
  const t = text.trimStart()
  if (t.startsWith(QUIET_TOKEN)) return t.slice(QUIET_TOKEN.length).trim() || null
  return flagged ? text : undefined
}

let nextId = 1

/** Stored kinds the chat renders (docs/reference/event-bus.md §3). `journal`
 * frames go to the detailed view instead. */
export const CHAT_KINDS = [
  'user_message',
  'event_message',
  'agent_message',
  'turn_end',
  'tool_call',
  'tool_result',
  'notice',
  'merge_offer',
]

/** Age past which a merge offer expires — mirrors
 * `bluedirector/secretary.py` MERGE_OFFER_TTL_MS (the offer event's
 * id encodes its UTC-ms timestamp). */
export const MERGE_OFFER_TTL_MS = 7 * 24 * 3600 * 1000
/** First page of a conversation — the latest events. */
const PAGE_LIMIT = 200

/** The conversation as chat bubbles. History comes from the REST
 * range endpoint; live events from the bus are applied through the
 * same `apply`, deduplicated by event id. */
export const useChatStore = defineStore('chat', () => {
  const messages = ref<ChatMsg[]>([])
  const sending = ref(false)
  /** A turn we didn't send is producing a reply (voice/automation). */
  const externalThinking = ref(false)
  /** Foreign turns whose "someone else is typing" is still open —
   * a turn's own close clears only its entry; unrelated turns ending
   * don't blink the indicator for a turn still waiting. */
  const thinkingTurnIds = new Set<string>()
  /** Store-era conflict from the bus snapshot — sends are refused
   * until the user fixes the store directory by hand. */
  const modeConflict = ref<ModeConflict | null>(null)
  /** Conversation shown, from the snapshot / conversation_changed. */
  const conversationRef = ref<string | null>(null)
  /** Older stored events exist above the first loaded page. */
  const hasOlder = ref(false)
  const loadingOlder = ref(false)
  /** turn_ids we minted for our own sends, still waiting for their
   * turn_end. They survive a socket drop: their replies come from
   * the catch-up. */
  const ownTurnIds = new Set<string>()
  /** Own sends not yet acknowledged by any server event — in the
   * send → `turn_queued`/`user_message` window they must not count as
   * the latest own turn (a still-running turn keeps it). */
  const unacked = new Set<string>()
  /** Own turns the user asked to have spoken aloud. */
  const speakTurnIds = new Set<string>()
  /** Optimistic bubble of each own send, by turn_id — flagged
   * `queued` while the prompt waits behind a running turn. */
  const ownBubbles = new Map<string, ChatMsg>()
  /** Open streaming bubble per turn_id (fed by live agent_chunks). */
  const streams = reactive(new Map<string, ChatMsg>())
  /** Live-boundary ↔ stored-echo reconciliation (services/echoMatch). */
  const echoes = new EchoLedger()
  /** Event ids already rendered — REST and live overlap. */
  const seen = new Set<number>()
  let oldestId: number | null = null
  /** Highest stored event id applied: the catch-up cursor. */
  let lastId = 0
  let loadGeneration = 0
  const speech = useSpeech()

  function push(
    role: ChatMsg['role'],
    text: string,
    source?: string,
    extra?: Partial<ChatMsg>
  ): ChatMsg {
    // Must be reactive: callers mutate the returned object (stream
    // deltas, streaming flag) and only proxy writes re-render.
    const msg = reactive<ChatMsg>({
      id: nextId++,
      role,
      source,
      text,
      ts: new Date().toISOString(),
      ...extra,
    })
    messages.value.push(msg)
    return msg
  }

  /** Point the chat at `ref`. A different conversation clears the
   * view; returns whether it changed. */
  function setConversation(ref: string | null): boolean {
    if (conversationRef.value === ref) return false
    conversationRef.value = ref
    loadGeneration++
    if (speech.speakingId.value != null) speech.stop()
    messages.value = []
    seen.clear()
    streams.clear()
    echoes.clear()
    ownTurnIds.clear()
    unacked.clear()
    speakTurnIds.clear()
    ownBubbles.clear()
    sending.value = false
    externalThinking.value = false
    thinkingTurnIds.clear()
    oldestId = null
    lastId = 0
    hasOlder.value = false
    return true
  }

  /** A foreign turn opened (live user/event message, or an open turn
   * adopted from a snapshot): the thinking indicator lights. */
  function markThinking(turnId: string | null) {
    if (turnId) thinkingTurnIds.add(turnId)
    externalThinking.value = true
  }

  /** A turn closed or produced its reply: drop only ITS thinking
   * mark — another foreign turn may still be open. An untracked close
   * clears when no turn is marked (history semantics). */
  function unmarkThinking(turnId: string | null) {
    if (turnId) thinkingTurnIds.delete(turnId)
    externalThinking.value = thinkingTurnIds.size > 0
  }

  function setModeConflict(conflict: ModeConflict | null) {
    modeConflict.value = conflict
    if (!conflict) return
    push(
      'system',
      `Store era conflict: conversations at ${conflict.store_dir} belong ` +
        `to the '${conflict.stored}' era but the backend is '${conflict.configured}' ` +
        '— move the directory aside or switch the backend back.',
      'task'
    )
    useUiStore().toast(
      'Conversation store belongs to another backend era — fix it manually',
      'error'
    )
  }

  /** The latest page of the current conversation. */
  async function loadLatest() {
    const ref = conversationRef.value
    if (!ref) return
    const generation = ++loadGeneration
    const res = await agent.events(ref, { limit: PAGE_LIMIT, kinds: CHAT_KINDS })
    if (generation !== loadGeneration) return
    for (const ev of res.events) apply(ev, false)
    hasOlder.value = res.has_more
    if (res.events.length) oldestId = res.events[0].id
  }

  /** The page above the oldest loaded event (scrolling up). */
  async function loadOlder() {
    const ref = conversationRef.value
    if (!ref || oldestId == null || !hasOlder.value || loadingOlder.value) return
    loadingOlder.value = true
    const generation = loadGeneration
    try {
      const res = await agent.events(ref, {
        before: oldestId,
        limit: PAGE_LIMIT,
        kinds: CHAT_KINDS,
      })
      if (generation !== loadGeneration) return
      const tail = messages.value
      messages.value = []
      for (const ev of res.events) apply(ev, false)
      messages.value.push(...tail)
      hasOlder.value = res.has_more
      if (res.events.length) oldestId = res.events[0].id
    } finally {
      loadingOlder.value = false
    }
  }

  /** Everything stored after the last event we saw (after a drop). */
  async function catchUp(): Promise<BusEvent[]> {
    const ref = conversationRef.value
    if (!ref) return []
    const res = await agent.events(ref, { after: lastId, limit: 1000, kinds: CHAT_KINDS })
    return res.events
  }

  /** Render one stored event, once. `live` = it came over the socket
   * (drives the "someone else is typing" state). */
  function apply(ev: BusEvent, live: boolean): ChatMsg | undefined {
    if (seen.has(ev.id)) return
    seen.add(ev.id)
    if (ev.id > lastId) lastId = ev.id
    const turnId = ev.turn_id ? String(ev.turn_id) : null
    const ts = new Date(idMs(ev.id)).toISOString()
    const text = String(ev.text ?? '')
    switch (ev.type) {
      case 'user_message':
        // Our own send is already on screen (optimistic bubble) — it
        // left the queue now that its turn started. A merged turn's
        // stored text is the joined batch: the bubble takes it.
        // (ownTurnIds also holds turns our prompts merged INTO — those
        // have no optimistic bubble and must render.)
        if (turnId && ownBubbles.has(turnId)) {
          const bubble = ownBubbles.get(turnId)!
          unqueue(turnId)
          if (bubble.text !== text) bubble.text = text
          return
        }
        push('user', text, String(ev.source ?? ''), {
          ts,
          ...(Array.isArray(ev.mentions) && ev.mentions.length
            ? { mentions: ev.mentions as FileMention[] }
            : {}),
        })
        if (live && ev.source !== busClientId) markThinking(turnId)
        return
      case 'event_message':
        push('system', text, String(ev.source ?? 'task'), { ts })
        if (live) markThinking(turnId)
        return
      case 'agent_message': {
        const quiet = quietBody(text, Boolean(ev.quiet))
        if (quiet === null) return // bare __QUIET__ leaked by an old server
        const lang =
          typeof ev.lang === 'string' && ev.lang !== 'und'
            ? ev.lang
            : undefined
        if (quiet !== undefined) {
          // Quiet messages never stream (no chunks / message_end):
          // always a complete bubble of their own.
          if (live) unmarkThinking(turnId)
          return push('agent', quiet, 'agent', { ts, quiet: true, lang })
        }
        const m = turnId
          ? turnMessage(
              turnId,
              text,
              Boolean(ev.interrupted),
              Number(ev.n ?? -1),
              lang,
              live
            )
          : push('agent', text, 'agent', { lang })
        if (m) m.ts = ts
        return m
      }
      case 'turn_end':
        // A prompt taken out of the queue never ran: drop its bubble
        // without touching the turn that is still running. `merged`
        // is the same removal, then the surviving turn it names
        // answers our prompt too.
        if (turnId && (ev.unqueued || ev.merged)) {
          dropQueuedTurn(
            turnId,
            ev.merged ? ((ev.merged_into as string | undefined) ?? null) : null
          )
          return
        }
        if (turnId)
          turnEnd(turnId, {
            interrupted: Boolean(ev.interrupted),
            error: ev.error,
            live,
          })
        return
      case 'tool_call':
        toolCall(String(ev.name ?? 'tool'), ev.args, (ev.call_id as string | null) ?? null, ts)
        return
      case 'tool_result':
        toolResult(String(ev.name ?? 'tool'), ev.response, (ev.call_id as string | null) ?? null)
        return
      case 'notice':
        push('system', text, String(ev.source ?? 'task'), { ts })
        return
      case 'merge_offer': {
        push('merge', '', String(ev.source ?? 'task'), {
          ts,
          mergeOffer: {
            blueId: String(ev.blue_id ?? ''),
            dispatchId: (ev.dispatch_id as string | null) ?? null,
            agent: (ev.agent as string | null) ?? null,
            project: (ev.project as string | null) ?? null,
            checkout: (ev.checkout as string | null) ?? null,
            checkoutName: (ev.checkout_name as string | null) ?? null,
            offerId: ev.id,
            status: 'pending',
          },
        })
        return
      }
    }
  }

  function isErrorResponse(response: unknown): boolean {
    return (
      response != null &&
      typeof response === 'object' &&
      'error' in (response as Record<string, unknown>)
    )
  }

  /** Submit a prompt over the bus — fire and forget. The reply
   * arrives as bus events like any other client's turn; `speak`
   * marks the turn so it is spoken once assigned to us. The prompt is
   * pinned to `opts.conversation` (default: the conversation on
   * screen); while a turn runs there the server queues it
   * (`turn_queued`) and sends it when that turn finishes.
   * `opts.mentions` are the composer's structured file references —
   * they ride the prompt's `mentions` field and expand server-side
   * into the turn's prompt add-on; a dropped send puts them back on
   * the draft. */
  async function send(
    text: string,
    source = 'web',
    opts: {
      speak?: boolean
      conversation?: string | null
      mentions?: FileMention[]
    } = {}
  ) {
    if (!text.trim() && !opts.mentions?.length) return
    if (modeConflict.value) {
      useUiStore().toast(
        'Store era conflict — fix the conversations directory manually',
        'error'
      )
      return
    }
    // Transient notices (e.g. "silence — nothing sent") live only
    // until the next real message.
    messages.value = messages.value.filter((m) => !m.transient)
    const turnId = crypto.randomUUID()
    const ref = opts.conversation ?? conversationRef.value
    // The optimistic bubble belongs to the conversation the prompt
    // is pinned to — a send bound elsewhere (a take that outlived a
    // switch) keeps only its turn bookkeeping here: no bubble, no
    // `unacked` (it counts as the latest own turn right away, like a
    // forwarded take). Its stored user_message renders on that view.
    const onScreen = ref === conversationRef.value
    const bubble = onScreen
      ? push('user', text, source, {
          turnId,
          ...(opts.mentions?.length ? { mentions: opts.mentions } : {}),
        })
      : undefined
    ownTurnIds.add(turnId)
    if (onScreen) unacked.add(turnId)
    if (bubble) ownBubbles.set(turnId, bubble)
    if (opts.speak) speakTurnIds.add(turnId)
    sending.value = true
    const msg: Record<string, unknown> = { type: 'prompt', text, turn_id: turnId }
    if (ref) msg.conversation = ref
    if (opts.mentions?.length) msg.mentions = opts.mentions
    if (!busSend(msg)) {
      push('system', 'Not connected to the secretary — message not sent', 'task')
      ownTurnIds.delete(turnId)
      unacked.delete(turnId)
      ownBubbles.delete(turnId)
      speakTurnIds.delete(turnId)
      sending.value = ownTurnIds.size > 0
      // The chips were drained for the send — put them back. Lazy
      // import: stores/mentions → plans → conversations → live
      // circles back to this module; a static edge puts CHAT_KINDS
      // in the TDZ for live's module body.
      if (opts.mentions?.length) {
        const { useMentionsStore } = await import('./mentions')
        useMentionsStore().restoreChips(ref, opts.mentions)
      }
    }
  }

  /** A server-minted turn of ours (a forwarded take): register it so
   * `sending`/`allowed()` treat it like a normal send. No optimistic
   * bubble — there is no transcript client-side; the arriving
   * `user_message` renders as a normal user bubble — and no `unacked`
   * entry, so it counts as the latest own turn right away. */
  function trackForwardedTurn(turnId: string, opts: { speak?: boolean } = {}) {
    ownTurnIds.add(turnId)
    if (opts.speak) speakTurnIds.add(turnId)
    sending.value = true
  }

  /** `turn_queued` for one of our sends — flag its bubble. */
  function markQueued(turnId: string): boolean {
    unacked.delete(turnId)
    const m = ownBubbles.get(turnId)
    if (!m) return false
    m.queued = true
    return true
  }

  /** The prompt's turn started (or was dropped) — not queued any more. */
  function unqueue(turnId: string) {
    unacked.delete(turnId)
    const m = ownBubbles.get(turnId)
    if (m) m.queued = false
  }



  /** Take a waiting prompt out of the queue of the conversation on
   * screen (bus `unqueue`). The server answers `turn_unqueued` +
   * `turn_end {unqueued}`; a prompt that already started is left
   * alone. Returns whether the request went out. */
  function dequeue(turnId: string): boolean {
    const msg: Record<string, unknown> = { type: 'unqueue', turn_id: turnId }
    if (conversationRef.value) msg.conversation = conversationRef.value
    if (busSend(msg)) return true
    useUiStore().toast('Not connected to the secretary — prompt still queued', 'error')
    return false
  }

  /** `turn_unqueued` / `turn_end {unqueued}` — the prompt was dropped
   * before running: remove its optimistic bubble and bookkeeping.
   * With `into` (`turn_end {merged}`) it folded into another prompt's
   * turn instead — same removal, but that turn answers our prompt:
   * follow it as ours and keep the speak request. Unlike `turnEnd`
   * it leaves `externalThinking` alone (the turn it waited behind is
   * still running). */
  function dropQueuedTurn(turnId: string, into: string | null = null) {
    unacked.delete(turnId)
    const spoke = speakTurnIds.delete(turnId)
    const m = ownBubbles.get(turnId)
    if (m) messages.value = messages.value.filter((b) => b.id !== m.id)
    ownBubbles.delete(turnId)
    if (ownTurnIds.delete(turnId) && ownTurnIds.size === 0) sending.value = false
    if (into && into !== turnId) {
      // The surviving turn is running — the merge is its ack.
      unacked.delete(into)
      ownTurnIds.add(into)
      sending.value = true
      if (spoke) speakTurnIds.add(into)
    }
  }

  /** Ask the backend to interrupt the in-flight secretary turn of
   * the conversation on screen — over the bus when connected, else
   * the REST fallback. */
  async function interrupt() {
    const msg: Record<string, unknown> = { type: 'interrupt' }
    if (conversationRef.value) msg.conversation = conversationRef.value
    if (busSend(msg)) return
    try {
      await agent.chatInterrupt(conversationRef.value)
    } catch {
      // Harmless no-op — the turn may have ended between tap and send.
    }
  }

  /** agent_chunk delta of a turn seen starting live — opens (or
   * appends to) its streaming bubble. */
  function turnDelta(turnId: string, delta: string): ChatMsg {
    let m = streams.get(turnId)
    if (!m) {
      m = push('agent', '', 'agent', { streaming: true })
      streams.set(turnId, m)
    }
    m.text += delta
    return m
  }

  /** A live `message_end` boundary (docs/reference/event-bus.md): the message is
   * complete — close the turn's open bubble with its full text, or add
   * one when the chunks never arrived. Returns the bubble to speak, or
   * undefined when its stored echo already rendered it (a catch-up
   * raced the boundary): a stray stream is then dropped. */
  function turnBoundary(turnId: string, text: string, n: number, lang?: string): ChatMsg | undefined {
    unmarkThinking(turnId)
    const norm = normText(text)
    if (echoes.boundarySeen(turnId, n, norm)) {
      dropStream(turnId)
      return undefined
    }
    const m = streams.get(turnId) ?? push('agent', '', 'agent')
    m.text = text
    m.lang = lang
    m.streaming = false
    streams.delete(turnId)
    echoes.noteBoundary(turnId, m.id, n, norm)
    return m
  }

  /** agent_message — the stored echo of a boundary-closed bubble fills
   * in its text and returns undefined (already rendered and judged at
   * the `message_end`); otherwise closes the turn's open bubble with
   * the full text, or adds a complete one. */
  function turnMessage(
    turnId: string,
    text: string,
    interrupted = false,
    n = -1,
    lang?: string,
    live = false
  ): ChatMsg | undefined {
    if (live) unmarkThinking(turnId)
    const norm = normText(text)
    const echoedId = echoes.takeEcho(turnId, n, norm)
    if (echoedId !== undefined) {
      const m = messages.value.find((b) => b.id === echoedId)
      if (m) {
        m.text = text
        m.lang = lang
        if (interrupted) m.interrupted = true
        return undefined
      }
    }
    // Rendered without a boundary — a live `message_end` for it may
    // still arrive; remember it so the boundary reconciles.
    echoes.noteEcho(turnId, n, norm)
    const m = streams.get(turnId)
    if (m) {
      m.text = text
      m.lang = lang
      m.streaming = false
      if (interrupted) m.interrupted = true
      streams.delete(turnId)
      return m
    }
    return push('agent', text, 'agent', interrupted ? { interrupted: true, lang } : { lang })
  }

  /** Removes the turn's open streaming bubble — a partial already
   * rendered by its stored echo. */
  function dropStream(turnId: string) {
    const m = streams.get(turnId)
    if (!m) return
    streams.delete(turnId)
    messages.value = messages.value.filter((b) => b.id !== m.id)
  }

  /** turn_end — close any open bubble and the turn's bookkeeping. */
  function turnEnd(
    turnId: string,
    opts: { interrupted?: boolean; error?: unknown; live?: boolean }
  ) {
    echoes.forgetTurn(turnId)
    const m = streams.get(turnId)
    if (m) {
      m.streaming = false
      if (opts.interrupted) {
        m.interrupted = true
        if (!m.text) m.text = '(interrupted)'
      }
      if (opts.error && !m.text) {
        m.text = String(opts.error)
        m.error = true
      }
      streams.delete(turnId)
    }
    unqueue(turnId)
    ownBubbles.delete(turnId)
    if (ownTurnIds.delete(turnId) && ownTurnIds.size === 0) sending.value = false
    speakTurnIds.delete(turnId)
    // History replay carries old turn_ends too — only a live end
    // resolves the thinking state a live open set.
    if (opts.live) unmarkThinking(turnId)
  }

  /** Turns open here right now (own sends and streaming bubbles). */
  function openTurns(): string[] {
    return [...new Set([...ownTurnIds, ...streams.keys()])]
  }

  /** After a reconnect's catch-up: of the turns that were open here
   * when the snapshot arrived (`candidates`), those the server no
   * longer has open and that got no turn_end (e.g. a server restart)
   * are over. Turns started after the snapshot are left alone. */
  function closeTurnsNotIn(open: Set<string>, candidates: string[]) {
    for (const turnId of candidates) {
      if (!open.has(turnId) && (ownTurnIds.has(turnId) || streams.has(turnId))) {
        turnEnd(turnId, { live: true })
      }
    }
  }

  /** tool_call — a pending tool row, inserted before an in-flight
   * streaming reply so rows keep record order. */
  function toolCall(name: string, args: unknown, callId: string | null, ts: string) {
    const msg = reactive<ChatMsg>({
      id: nextId++,
      role: 'tool',
      text: '',
      ts,
      name,
      args,
      callId: callId ?? undefined,
      pending: true,
    })
    const idx = messages.value.findIndex((m) => m.streaming)
    if (idx >= 0) messages.value.splice(idx, 0, msg)
    else messages.value.push(msg)
  }

  /** tool_result — completes the matching pending row by call_id. */
  function toolResult(name: string, response: unknown, callId: string | null) {
    for (let i = messages.value.length - 1; i >= 0; i--) {
      const m = messages.value[i]
      if (m.role !== 'tool' || !m.pending) continue
      if (callId ? m.callId === callId : m.name === name) {
        m.pending = false
        m.response = response
        m.error = isErrorResponse(response)
        return
      }
    }
  }

  return {
    messages,
    sending,
    externalThinking,
    markThinking,
    modeConflict,
    conversationRef,
    hasOlder,
    loadingOlder,
    push,
    setConversation,
    setModeConflict,
    loadLatest,
    loadOlder,
    catchUp,
    apply,
    send,
    trackForwardedTurn,
    interrupt,
    turnDelta,
    turnBoundary,
    turnEnd,
    markQueued,
    unqueue,
    dequeue,
    dropQueuedTurn,
    closeTurnsNotIn,
    openTurns,
    isOwnTurn: (turnId: string) => ownTurnIds.has(turnId),
    wantsSpeech: (turnId: string) => speakTurnIds.has(turnId),
    /** The newest own turn still open that the server is actually
     * running — only it speaks. Queued prompts and sends not yet
     * acknowledged don't count: a prompt waiting in the queue never
     * dethrones the running turn. */
    latestOwnTurn: () =>
      [...ownTurnIds]
        .filter((t) => !unacked.has(t) && !ownBubbles.get(t)?.queued)
        .pop() ?? null,
  }
})
