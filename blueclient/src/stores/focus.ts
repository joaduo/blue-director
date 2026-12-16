import { defineStore } from 'pinia'
import { computed } from 'vue'
import { agent, ApiError, type SessionIdentity } from '../services/api'
import { useSpeech } from '../composables/useSpeech'
import { useChatStore } from './chat'
import { useConversationsStore } from './conversations'
import { useSecretaryFramesStore } from './secretaryFrames'
import { usePlansStore } from './plans'
import { useSpeechTurnsStore } from './speechTurns'
import { useLiveStore } from './live'
import { useUiStore } from './ui'

/** Conversation focus + self-healing: which conversation the stage
 * shows (pinned or following the server), the identity/binding of
 * that conversation, and the missed-switch recovery — a hinted stale
 * session is revalidated over REST rather than waited out. */
export const useFocusStore = defineStore('focus', () => {
  /** Server epoch of the SERVER-CURRENT conversation — orders
   * snapshots/switches. Decoupled, it only orders `serverCurrentRef`
   * updates; a pinned focus is never judged stale by it. */
  let conversationVersion = -1
  const version = computed(() => conversationVersion)
  /** Something hinted the server moved on (a foreign ref); a
   * GET /session resolves it. */
  let sessionStale = false
  let revalidateTimer: ReturnType<typeof setTimeout> | null = null
  let revalidateAttempts = 0
  const RESYNC_DEBOUNCE_MS = 300
  const RESYNC_RETRY_MS = 3000
  const RESYNC_MAX_ATTEMPTS = 3

  let focusGeneration = 0
  /** A fallback awaiting GET /session — deleted + refused can both
   * name the same lost pin. */
  let fallingBack: string | null = null

  /** A hello_ack resolved the session — the stale/retry state of any
   * pending revalidation goes away and the snapshot's version is the
   * new baseline. */
  function noteSnapshot(snapshotVersion: number) {
    sessionStale = false
    revalidateAttempts = 0
    if (revalidateTimer) {
      clearTimeout(revalidateTimer)
      revalidateTimer = null
    }
    if (snapshotVersion >= 0) conversationVersion = snapshotVersion
  }

  const bumpVersion = (v: number) => {
    conversationVersion = Math.max(conversationVersion, v)
  }

  /** Apply a session identity (conversation_changed / GET /session).
   * `guarded` for REST answers, which can race a newer live switch —
   * an older version naming a different ref marks the state stale
   * instead of regressing. */
  function applyConversationIdentity(
    s: SessionIdentity,
    guarded = false
  ): boolean {
    const chat = useChatStore()
    const convs = useConversationsStore()
    const ref = s.ref ?? null
    const version = Number(s.conversation_version ?? -1)
    if (
      guarded &&
      ref !== chat.conversationRef &&
      version >= 0 &&
      version < conversationVersion
    ) {
      sessionStale = true
      return false
    }
    sessionStale = false
    if (version >= 0) conversationVersion = version
    moveStage(ref)
    if (ref) convs.setServerCurrent(ref, (s.title as string | null) ?? null)
    bindFrames(s)
    return true
  }

  /** Point the chat at `ref`: a different conversation clears the
   * view, adopts the turns still running there and loads its latest
   * page. Returns whether it moved. */
  function moveStage(ref: string | null): boolean {
    const chat = useChatStore()
    if (!chat.setConversation(ref)) return false
    const turns = useSpeechTurnsStore()
    turns.clearTurns()
    turns.adoptOpenTurns(ref)
    const speech = useSpeech()
    if (speech.busy()) speech.stop()
    void chat.loadLatest()
    return true
  }

  /** A conversation binding (snapshot / session / identity) → the
   * journal store. Defaults absent from the payload are kept. */
  function bindFrames(s: SessionIdentity) {
    const opt = (v: unknown) => (v === undefined ? undefined : ((v as string | null) ?? null))
    useSecretaryFramesStore().setBinding({
      ref: s.ref ?? null,
      blueId: (s.blue_id as string | null) ?? null,
      backend: (s.backend as string | null) ?? null,
      agent: (s.agent as string | null) ?? null,
      model: (s.model as string | null) ?? null,
      defaultAgent: opt(s.default_agent),
      defaultModel: opt(s.default_model),
    })
  }

  /** Decoupled: a server-side switch (`conversation_changed`) only
   * moves `serverCurrentRef` — the stage stays on the pinned one. An
   * older epoch can't regress it; a switch naming the conversation on
   * screen still refreshes its binding (e.g. a model re-pick). */
  function applyServerSwitch(s: SessionIdentity) {
    const chat = useChatStore()
    const convs = useConversationsStore()
    const version = Number(s.conversation_version ?? -1)
    if (version >= 0 && version < conversationVersion) return
    if (version >= 0) conversationVersion = version
    const ref = s.ref ?? null
    if (ref) convs.setServerCurrent(ref, (s.title as string | null) ?? null)
    if (ref && ref === chat.conversationRef) bindFrames(s)
  }

  /** Decoupled selection: pin this tab to `ref` (focus goes out on the
   * socket before any later prompt), move the stage, then take the
   * conversation's own binding from `GET /conversations/{ref}/identity`
   * — never the global resume, so no other client moves. */
  async function focusOn(ref: string, title: string | null = null) {
    const convs = useConversationsStore()
    convs.setPinned(ref)
    showPinned(ref, title)
    await refreshFocusIdentity(ref)
  }

  /** Stage + header + provisional journal binding for a pinned ref
   * (from its listing row until the identity answer lands). */
  function showPinned(ref: string, title: string | null = null): boolean {
    const convs = useConversationsStore()
    const frames = useSecretaryFramesStore()
    const row = convs.items.find((e) => e.ref === ref)
    convs.setCurrent(ref, title ?? row?.title ?? null)
    const switched = moveStage(ref)
    if (switched) {
      frames.setBinding({
        ref,
        blueId: row?.blue_id ?? null,
        backend: frames.backend,
        agent: row?.agent ?? null,
        model: row?.model ?? null,
      })
    }
    return switched
  }

  /** The pinned conversation's binding over REST. A 404 means it is
   * gone — fall back like a `focus_refused`. */
  async function refreshFocusIdentity(ref: string) {
    const gen = ++focusGeneration
    const chat = useChatStore()
    const convs = useConversationsStore()
    const live = useLiveStore()
    try {
      const s = await agent.conversationIdentity(ref)
      if (gen !== focusGeneration || chat.conversationRef !== ref) return
      bindFrames(s)
      if (s.title) convs.applyTitle(ref, s.title)
    } catch (e) {
      if (e instanceof ApiError && e.status === 404) {
        await focusFallback(ref, 'refused')
      } else {
        live.log('bus', `identity of ${ref} failed: ${e}`)
      }
    }
  }

  /** The pinned conversation was deleted or refused: stay decoupled,
   * re-pin to `next` (default: server current), announce it, reload
   * the view and say so. No-op once the pin already moved on. */
  async function focusFallback(
    lost: string,
    reason: 'deleted' | 'refused',
    next: string | null = null
  ) {
    const convs = useConversationsStore()
    const live = useLiveStore()
    if (convs.pinnedRef !== lost || fallingBack === lost) return
    const lostTitle = convs.titleOf(lost)
    let target = next && next !== lost ? next : convs.serverCurrentRef
    if (!target || target === lost) {
      fallingBack = lost
      try {
        target = (await agent.session()).ref ?? null
      } catch (e) {
        live.log('bus', `focus fallback failed: ${e}`)
        return
      } finally {
        fallingBack = null
      }
    }
    if (!target || convs.pinnedRef !== lost) return
    useUiStore().toast(
      `“${lostTitle}” ${reason === 'deleted' ? 'was deleted' : 'is not available'} — showing “${convs.titleOf(target)}” (still independent)`,
      'info'
    )
    await focusOn(target)
    void convs.refresh()
  }

  /** The link/unlink toggle. Decoupling pins what is on screen (no
   * stage move); coupling drops the pin and follows server current
   * again via GET /session — unless no other coupled follower is
   * connected, in which case the server makes this tab the leader and
   * moves the global conversation to what it shows (the focus message
   * carries it as `current`, ahead of the GET). */
  async function setDecoupled(on: boolean) {
    const chat = useChatStore()
    const convs = useConversationsStore()
    const live = useLiveStore()
    if (on === convs.decoupled) return
    if (on) {
      const ref = chat.conversationRef ?? convs.serverCurrentRef
      if (!ref) return
      convs.setPinned(ref)
      live.log('session', `focus pinned to ${ref}`)
      return
    }
    convs.setPinned(null, chat.conversationRef ?? convs.pinnedRef)
    live.log('session', 'focus follows server current')
    try {
      const s = await agent.session()
      if (convs.decoupled) return // re-pinned meanwhile
      applyConversationIdentity(s, false)
      void convs.refresh()
      void usePlansStore().refresh()
    } catch (e) {
      live.log('bus', `session check failed: ${e}`)
      requestRevalidate('coupled again')
    }
  }

  /** A tool call in the conversation this decoupled tab shows created
   * or resumed `ev.ref` (`from_ref`, docs/reference/event-bus.md §11): the
   * user's current conversation moved there. Coupled tabs already
   * follow the global switch. */
  function followsToolSwitch(ev: Record<string, unknown>): boolean {
    const convs = useConversationsStore()
    return (
      convs.decoupled &&
      typeof ev.from_ref === 'string' &&
      typeof ev.ref === 'string' &&
      ev.from_ref === convs.pinnedRef &&
      ev.ref !== convs.pinnedRef
    )
  }

  /** Debounced GET /session — several stale hints fold into one. */
  function requestRevalidate(reason: string) {
    // Decoupled, foreign refs are ordinary background traffic and the
    // pinned ref is client-owned — nothing to revalidate.
    if (useConversationsStore().decoupled) return
    sessionStale = true
    if (revalidateTimer) return
    revalidateTimer = setTimeout(() => {
      revalidateTimer = null
      void revalidateSession(reason)
    }, RESYNC_DEBOUNCE_MS)
  }

  /** The self-healing half of the bus contract: a missed
   * conversation_changed is resolved server-side, not by waiting for
   * the next socket (docs/reference/event-bus.md). */
  async function revalidateSession(reason: string) {
    const live = useLiveStore()
    try {
      const s = await agent.session()
      if (live.isSyncing()) return // a snapshot catch-up is converging already
      if (useConversationsStore().decoupled) {
        sessionStale = false
        revalidateAttempts = 0
        return
      }
      if (applyConversationIdentity(s, true)) {
        revalidateAttempts = 0
        live.log('session', `resync (${reason}): ${s.ref} — ${s.title ?? ''}`)
        useConversationsStore().refresh()
        usePlansStore().refresh()
      } else if (sessionStale) {
        scheduleRevalidateRetry(reason)
      } else {
        revalidateAttempts = 0
      }
    } catch (e) {
      live.log('bus', `session check failed: ${e}`)
      scheduleRevalidateRetry(reason)
    }
  }

  /** Retry after a short wait; past the cap the state stays stale —
   * the next event, hello_ack or send retries it. */
  function scheduleRevalidateRetry(reason: string) {
    if (++revalidateAttempts > RESYNC_MAX_ATTEMPTS) {
      revalidateAttempts = 0
      return
    }
    revalidateTimer = setTimeout(() => {
      revalidateTimer = null
      void revalidateSession(reason)
    }, RESYNC_RETRY_MS)
  }

  return {
    version,
    noteSnapshot,
    bumpVersion,
    applyConversationIdentity,
    applyServerSwitch,
    bindFrames,
    focusOn,
    showPinned,
    refreshFocusIdentity,
    focusFallback,
    setDecoupled,
    followsToolSwitch,
    requestRevalidate,
  }
})
