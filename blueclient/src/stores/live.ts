import { defineStore } from 'pinia'
import { ref } from 'vue'
import { busClientId, connectEvents, type EventsConn } from '../services/ws'
import type { SessionIdentity } from '../services/api'
import { storage } from '../services/storage'
import { useSpeech } from '../composables/useSpeech'
import { useTakeStore } from './take'
import { useSettingsStore } from './settings'
import { useAgentsStore } from './agents'
import { useAgentChatsStore } from './agentChats'
import { useSecretaryFramesStore } from './secretaryFrames'
import { CHAT_KINDS, useChatStore } from './chat'
import { evLang, useSpeechTurnsStore } from './speechTurns'
import { useFocusStore } from './focus'
import { useBookmarksStore } from './bookmarks'
import { useConversationsStore } from './conversations'
import { usePlansStore } from './plans'
import { usePlanQueuesStore } from './planQueues'
import { useProjectTreeStore } from './projectTree'
import { useUiStore } from './ui'
import {
  useNotificationsStore,
  type LeftoverProcess,
} from './notifications'
import type { ActivityItem, BusEvent, FileMention } from '../types'

let activityId = 1
const MAX_ACTIVITY = 100

/** Kinds that belong to a conversation's history (docs/reference/event-bus.md). */
const STORED_KINDS = new Set([...CHAT_KINDS, 'journal'])

// Keys of the replay era (watermarks) — meaningless now.
storage.remove('blue-speech-done-seq')
storage.remove('blue-speech-read-until')

/** Owns the /events WebSocket and applies the bus contract
 * (docs/reference/event-bus.md): the socket brings live events only; on every
 * hello_ack the client catches up over REST, merges by event id, and
 * speaks only what the server assigned to it and its policy allows. */
export const useLiveStore = defineStore('live', () => {
  const connected = ref(false)
  const macRecording = ref(false)
  const webClients = ref(0)
  const feed = ref<ActivityItem[]>([])
  let conn: EventsConn | null = null
  const turns = useSpeechTurnsStore()
  const focus = useFocusStore()
  /** Live events that arrived while catching up over REST. */
  // Live events buffer until the snapshot catch-up converges — also
  // during the connect→hello_ack gap: a pre-snapshot event applied
  // straight into the store is wiped by setConversation's reset, and
  // its id stays in `seen` so the REST re-fetch skips it forever.
  let buffer: BusEvent[] | null = []
  let syncGeneration = 0
  function log(kind: string, text: string) {
    feed.value.push({
      id: activityId++,
      ts: new Date().toISOString(),
      kind,
      text,
    })
    if (feed.value.length > MAX_ACTIVITY) {
      feed.value.splice(0, feed.value.length - MAX_ACTIVITY)
    }
  }

  /** An event of a turn running in another conversation (it went to
   * the background, or was sent there): not rendered here — its
   * conversation shows it when opened. A finished own turn toasts. */
  function onBackground(ev: BusEvent, ref: string) {
    if (ev.type !== 'turn_end') return
    const convs = useConversationsStore()
    const chat = useChatStore()
    if (ev.source === busClientId) {
      const title = convs.titleOf(ref)
      useUiStore().toast(
        ev.error ? `Turn failed in “${title}”` : `Reply ready in “${title}”`,
        ev.error ? 'error' : 'success'
      )
    }
    // A forwarded take's turn can still be in our own-turn
    // bookkeeping here (its 202 landed after the switch) — close it
    // out so `sending` can't stick. Render-free: no stream or bubble
    // of a background turn is open in this view.
    const turnId = ev.turn_id ? String(ev.turn_id) : null
    if (turnId && chat.isOwnTurn(turnId)) {
      chat.turnEnd(turnId, {
        interrupted: Boolean(ev.interrupted),
        error: ev.error,
      })
    }
    convs.refresh()
  }

  /** hello_ack: take the state, switch conversation if needed, catch
   * up over REST, then replay the live events buffered meanwhile. */
  async function onSnapshot(ev: BusEvent) {
    const chat = useChatStore()
    const convs = useConversationsStore()
    const frames = useSecretaryFramesStore()
    const gen = ++syncGeneration
    buffer = []
    const version = Number(ev.conversation_version ?? -1)
    focus.noteSnapshot(version)
    const openHere = chat.openTurns()
    const presence = (ev.presence ?? {}) as Record<string, unknown>
    webClients.value = Number(presence.web ?? 0)
    // The snapshot names the SERVER-CURRENT conversation; a pinned
    // tab stays on its own ref (re-announced in our hello).
    const serverRef = (ev.ref as string | undefined) ?? null
    if (serverRef) convs.setServerCurrent(serverRef, (ev.title as string | null) ?? null)
    const ref = convs.pinnedRef ?? serverRef
    const switched = chat.setConversation(ref)
    if (switched) turns.clearTurns()
    if (ref === serverRef) {
      focus.bindFrames({
        ...(ev as SessionIdentity),
        ref,
        default_agent: (ev.default_agent as string | null) ?? null,
        default_model: (ev.default_model as string | null) ?? null,
      })
    } else if (ref) {
      // Pinned elsewhere: defaults are global, the binding is the
      // pinned conversation's own — from its identity.
      frames.setBinding({
        ref,
        blueId: frames.blueId,
        backend: (ev.backend as string | null) ?? frames.backend,
        agent: frames.agent,
        model: frames.model,
        defaultAgent: (ev.default_agent as string | null) ?? null,
        defaultModel: (ev.default_model as string | null) ?? null,
      })
      // Restored after a reload, or a reconnect that may have missed a
      // conversation_identity — re-read the pinned binding.
      void focus.refreshFocusIdentity(ref)
    }
    if (ref && convs.current?.ref !== ref) {
      convs.setCurrent(
        ref,
        ref === serverRef
          ? ((ev.title as string | null) ?? null)
          : (convs.items.find((e) => e.ref === ref)?.title ?? null)
      )
    }
    const open = new Set<string>()
    const openTurns = (ev.open_turns ?? []) as Record<string, unknown>[]
    convs.applySnapshot(
      ev.queued as Record<string, never[]> | undefined,
      openTurns.map((t) => ({
        turn_id: String(t.turn_id),
        ref: (t.ref as string | undefined) ?? serverRef ?? undefined,
      }))
    )
    // Prompts still waiting in server queues keep their "was queued"
    // mark across a reconnect: the turn that runs them later stays
    // polite, and an own queued bubble never counts as the latest one.
    for (const items of Object.values(ev.queued ?? {})) {
      for (const item of items as Record<string, unknown>[]) {
        const queuedTurnId = String(item.turn_id ?? '')
        if (!queuedTurnId) continue
        turns.noteQueued(queuedTurnId)
        chat.markQueued(queuedTurnId)
      }
    }
    for (const t of openTurns) {
      const turnId = String(t.turn_id)
      // Turns of other conversations run in the background.
      if ((t.ref ?? serverRef) !== ref) continue
      open.add(turnId)
      turns.adoptTurn(turnId, {
        target: String(t.target),
        source: String(t.source ?? ''),
        sourceKind: String(t.source_kind ?? 'user'),
      })
    }
    // Agent sessions aren't in the snapshot — re-pull so events
    // missed while the socket was down can't leave a stale state.
    void useAgentsStore().refresh()
    try {
      if (switched) {
        chat.setModeConflict((ev.mode_conflict as never) ?? null)
        await chat.loadLatest()
      } else {
        await turns.catchUp()
        await frames.catchUp()
      }
    } catch (e) {
      log('bus', `catch-up failed: ${e}`)
    }
    if (gen !== syncGeneration) return // a newer snapshot took over
    chat.closeTurnsNotIn(open, openHere)
    const pending = buffer ?? []
    buffer = null
    for (const b of pending) onLive(b)
  }

  function onEvent(ev: BusEvent) {
    if (ev.type === 'hello_ack') {
      void onSnapshot(ev)
      return
    }
    if (buffer) {
      buffer.push(ev)
      return
    }
    onLive(ev)
  }

  /** Secretary traffic while an agent chat owns the stage → badge
   * the conversations rail button. In drawer mode the secretary
   * stays visible beside the column, so nothing is unread. */
  function secretaryUnread() {
    if (useAgentChatsStore().activeChat && useSettingsStore().agentChatStage) {
      useUiStore().unreadSecretary = true
    }
  }

  /** Store refreshes a bus event kicks off — the INVALIDATES map
   * below lists which, per event type. `projects` is conditional:
   * the projects drawer's state is probed server-side per call —
   * only re-ask while the drawer is open. */
  const refreshers = {
    convs: () => void useConversationsStore().refresh(),
    plans: () => void usePlansStore().refresh(),
    planQueues: () => void usePlanQueuesStore().refresh(),
    agents: () => void useAgentsStore().refresh(),
    projects: () => {
      if (useUiStore().drawer === 'projects') {
        void useProjectTreeStore().refresh()
      }
    },
  } as const

  const INVALIDATES: Record<string, readonly (keyof typeof refreshers)[]> = {
    draft_created: ['plans'],
    conversation_changed: ['convs', 'plans'],
    conversation_created: ['convs'],
    conversation_identity: ['convs'],
    conversation_deleted: ['convs', 'plans'],
    focus_directive: ['convs'],
    conversation_titled: ['convs', 'plans'],
    conversation_archived: ['convs'],
    conversation_organized: ['convs'],
    agent_started: ['agents', 'plans', 'projects'],
    agent_resumed: ['agents', 'projects'],
    agent_finished: ['agents', 'plans', 'planQueues', 'projects'],
    agent_interrupted: ['agents', 'plans', 'planQueues', 'projects'],
    agent_permission: ['agents'],
    plan_queue_changed: ['planQueues', 'projects'],
    checkout_claim_changed: ['projects'],
  }

  /** Kick the store refreshes a bus event implies (INVALIDATES). */
  function invalidate(type: string) {
    for (const r of INVALIDATES[type] ?? []) refreshers[r]()
  }

  /** A prompt authored anywhere (user_message / event_message): mark
   * the turn live + thinking, apply it and log foreign traffic. */
  function onInbound(ev: BusEvent, turnId: string | null) {
    const chat = useChatStore()
    const frames = useSecretaryFramesStore()
    if (turnId) turns.noteTurn(turnId)
    // "Someone else is typing" is a live-socket state — set it
    // here, not inside apply: an event REST already fetched is
    // deduped there and its live side-effects would be lost.
    if (ev.type === 'event_message' || ev.source !== busClientId)
      chat.markThinking(turnId)
    chat.apply(ev, true)
    if (ev.type === 'event_message') frames.onEvent(ev)
    if (ev.source !== busClientId) {
      secretaryUnread()
      log(ev.type === 'user_message' ? 'user' : 'system', `${ev.source}: ${String(ev.text).slice(0, 80)}`)
    }
  }

  /** A stored non-turn event — apply + journal. */
  function onStored(ev: BusEvent) {
    useChatStore().apply(ev, true)
    useSecretaryFramesStore().onEvent(ev)
  }

  /** A finished/interrupted agent session — refresh + toast. */
  function onAgentEnded(ev: BusEvent) {
    invalidate(ev.type)
    const kind = String(ev.exit_kind ?? ev.state ?? 'done')
    log('agent', `agent ${ev.blue_id} ${kind}`)
    if (ev.type === 'agent_interrupted') {
      useUiStore().toast(`Agent ${ev.blue_id} interrupted`, 'info')
    } else if (kind === 'error') {
      useUiStore().toast(`Agent ${ev.blue_id} failed`, 'error')
    } else if (ev.blue_id) {
      // Successful finish — the stored merge_offer bubble in the
      // conversation is the merge surface; the toast stays a
      // plain notice.
      useUiStore().toast(`Agent ${ev.blue_id} finished`, 'success')
    }
  }

  /** One handler per bus event type — adding a bus event is a
   * one-line registration. Handlers only run for events that pass
   * `onLive`'s queue/turn bookkeeping and the foreign-ref filter. */
  const handlers: Record<string, (ev: BusEvent, turnId: string | null) => void> = {
    client_presence(ev) {
      webClients.value = Number(ev.web ?? 0)
    },
    speak_mute(ev) {
      log('speech', `server TTS ${ev.muted ? 'muted' : 'unmuted'}`)
    },
    speech_assign(ev, turnId) {
      const chat = useChatStore()
      const convs = useConversationsStore()
      // The assign is stamped with the conversation its turn is
      // bound to and the server's active version: coupled, a foreign
      // ref at a newer version means we missed a switch; otherwise
      // the turn runs in a conversation not on screen — never spoken
      // here (this filter is what keeps us silent while we look
      // elsewhere: a user turn stays assigned to its submitter).
      if (ev.ref && chat.conversationRef && ev.ref !== chat.conversationRef) {
        const version = Number(ev.conversation_version ?? -1)
        if (!convs.decoupled && (version < 0 || version > focus.version)) {
          focus.requestRevalidate(`assign for ${ev.ref}`)
        }
        return
      }
      if (turnId) {
        turns.applyAssign(turnId, {
          target: String(ev.target),
          source: String(ev.source ?? ''),
          sourceKind: String(ev.source_kind ?? 'user'),
        })
      }
    },
    user_message: onInbound,
    event_message: onInbound,
    notice: onStored,
    tool_result: onStored,
    merge_offer(ev) {
      // The stored record IS the bubble — status resolves in the
      // background via the merge-status endpoint. The journal view
      // (blue-agent backend) renders it from frames.offers instead.
      onStored(ev)
      secretaryUnread()
    },
    tool_call(ev) {
      onStored(ev)
      secretaryUnread()
      log('tool', `tool_call: ${ev.name}`)
    },
    journal(ev) {
      useSecretaryFramesStore().onEvent(ev)
    },
    agent_message(ev, turnId) {
      const m = useChatStore().apply(ev, true)
      // Quiet messages are text-only: never spoken.
      if (turnId && m && !m.quiet) {
        if (turns.hasAssign(turnId)) {
          const st = turns.speechFor(turnId)
          if (st) turns.speakMessage(turnId, st, String(ev.text ?? ''), m.id, evLang(ev))
        } else {
          // Assign hasn't landed — hold it; the replay decides.
          turns.holdEvent(turnId, {
            kind: 'message',
            text: String(ev.text ?? ''),
            bubbleId: m.id,
            lang: evLang(ev),
          })
        }
      }
      secretaryUnread()
    },
    turn_end(ev, turnId) {
      if (turnId) {
        turns.turnEnded(turnId, Boolean(ev.interrupted))
        useChatStore().apply(ev, true)
      }
    },
    agent_chunk(ev, turnId) {
      // Only turns we saw start: an orphan chunk (we joined mid-
      // message) waits for its complete agent_message.
      if (!turnId || !turns.isLive(turnId)) return
      const text = String(ev.text ?? '')
      // Chunks carry `lang` early (detected on the accumulated
      // text) — restamp now so the voice switches before
      // message_end rather than after it.
      const lang = evLang(ev)
      const m = useChatStore().turnDelta(turnId, text)
      if (!turns.hasAssign(turnId)) {
        // Assign hasn't landed — hold it; the replay decides.
        turns.holdEvent(turnId, { kind: 'delta', text, bubbleId: m.id, lang })
      } else {
        const st = turns.speechFor(turnId)
        if (st) turns.speechDelta(turnId, st, text, m.id, lang)
      }
      secretaryUnread()
    },
    message_end(ev, turnId) {
      // A complete message's live boundary (docs/reference/event-bus.md): its
      // bubble closes and it is spoken now — the stored agent_message
      // echo only reconciles it later (chat.apply returns nothing for
      // it), never a second render or reading.
      if (!turnId || !turns.isLive(turnId)) return
      const text = String(ev.text ?? '')
      const lang = evLang(ev)
      const m = useChatStore().turnBoundary(turnId, text, Number(ev.n ?? -1), lang)
      if (!m) {
        turns.discardPartial(turnId, lang)
        return
      }
      if (!turns.hasAssign(turnId)) {
        // Assign hasn't landed — hold it; the replay decides.
        turns.holdEvent(turnId, { kind: 'message', text, bubbleId: m.id, lang })
      } else {
        const st = turns.speechFor(turnId)
        if (st) turns.speakMessage(turnId, st, text, m.id, lang)
      }
      secretaryUnread()
    },
    'voice.button_press'(ev) {
      const take = useTakeStore()
      const action = String(ev.action ?? 'toggle')
      if (action === 'press') take.press()
      else if (action === 'release') take.release()
      else take.toggle()
    },
    'voice.speak_stop'() {
      useSpeech().stop()
    },
    'voice.speak_repeat'() {
      useTakeStore().repeat()
    },
    'voice.recording_state'(ev) {
      macRecording.value = Boolean(ev.recording)
    },
    draft_created(ev) {
      log('plan', `draft created: ${ev.path}`)
      invalidate('draft_created')
    },
    conversation_changed(ev) {
      const convs = useConversationsStore()
      if (focus.followsToolSwitch(ev)) {
        focus.applyServerSwitch(ev as SessionIdentity)
        void focus.focusOn(String(ev.ref), (ev.title as string | null) ?? null)
        invalidate('conversation_changed')
        log('session', `followed ${ev.from_ref} -> ${ev.ref}`)
      } else if (convs.decoupled) {
        // Server current moved — this tab stays where it is pinned.
        focus.applyServerSwitch(ev as SessionIdentity)
        invalidate('conversation_changed')
        log('session', `server current: ${ev.ref} — ${ev.title ?? ''}`)
      } else if (focus.applyConversationIdentity(ev as SessionIdentity, true)) {
        invalidate('conversation_changed')
        log('session', `conversation: ${ev.ref} — ${ev.title ?? ''}`)
      } else {
        // A stale snapshot naming a different ref — the REST answer
        // decides which side is right.
        focus.requestRevalidate('stale conversation_changed')
      }
    },
    conversation_created(ev) {
      // Any client made one (activated or not) — list it. Made by a
      // tool in the conversation this decoupled tab shows: follow.
      if (focus.followsToolSwitch(ev)) {
        void focus.focusOn(String(ev.ref), (ev.title as string | null) ?? null)
      }
      invalidate('conversation_created')
      log('session', `created ${ev.ref}: ${ev.title ?? ''}`)
    },
    conversation_identity(ev) {
      const chat = useChatStore()
      const convs = useConversationsStore()
      // A binding changed (agent/model re-pick, first blue_id) — only
      // the conversation on screen feeds the journal header.
      if (ev.ref && ev.ref === chat.conversationRef) {
        focus.bindFrames(ev as SessionIdentity)
      }
      if (typeof ev.title === 'string' && ev.ref) {
        convs.applyTitle(String(ev.ref), ev.title || null)
      }
      invalidate('conversation_identity')
    },
    conversation_deleted(ev) {
      // A deleted server-current one already got its
      // conversation_changed; a pinned one falls back here.
      const convs = useConversationsStore()
      const gone = String(ev.ref ?? '')
      if (gone && convs.pinnedRef === gone) {
        void focus.focusFallback(gone, 'deleted', (ev.current as string | null) ?? null)
      }
      invalidate('conversation_deleted')
      // Bookmarks pointing at the deleted conversation are now dead
      // links — the listing recomputes their flags on refetch.
      useBookmarksStore().notifyChanged()
      log('session', `deleted ${gone}`)
    },
    focus_directive(ev) {
      // This tab's own tool request ran isolated (a decoupled
      // new/resume — the global conversation did not move): re-pin
      // to the named ref — the same move as a from_ref follow.
      const convs = useConversationsStore()
      if (
        ev.client_id === busClientId &&
        convs.decoupled &&
        typeof ev.ref === 'string' &&
        ev.ref !== convs.pinnedRef
      ) {
        void focus.focusOn(ev.ref, (ev.title as string | null) ?? null)
        invalidate('focus_directive')
        log('session', `focus directive -> ${ev.ref}`)
      }
    },
    focus_refused(ev) {
      const convs = useConversationsStore()
      if (
        ev.client_id === busClientId &&
        convs.pinnedRef &&
        ev.conversation === convs.pinnedRef
      ) {
        void focus.focusFallback(convs.pinnedRef, 'refused')
      }
    },
    conversation_titled(ev) {
      const chat = useChatStore()
      const convs = useConversationsStore()
      if (ev.ref === chat.conversationRef && ev.conversation_version != null) {
        focus.bumpVersion(Number(ev.conversation_version))
      }
      convs.applyTitle(String(ev.ref), String(ev.title ?? '') || null)
      invalidate('conversation_titled') // retitle renames the plan dir
      log('session', `titled ${ev.ref}: ${ev.title}`)
    },
    conversation_archived(ev) {
      useConversationsStore().applyArchived(String(ev.ref), Boolean(ev.archived))
      invalidate('conversation_archived')
      log(
        'session',
        `${Boolean(ev.archived) ? 'archived' : 'unarchived'} ${ev.ref}`
      )
    },
    conversation_organized(ev) {
      useConversationsStore().applyOrganized(
        String(ev.ref),
        Array.isArray(ev.projects) ? (ev.projects as string[]) : undefined,
        Array.isArray(ev.tags) ? (ev.tags as string[]) : undefined
      )
      invalidate('conversation_organized')
      log('session', `organized ${ev.ref}`)
    },
    agent_started(ev) {
      invalidate('agent_started')
      log(
        'agent',
        `agent started: ${ev.agent} on ${ev.project} (${ev.blue_id})`
      )
    },
    agent_resumed(ev) {
      // A follow-up message woke a done session — running again.
      invalidate('agent_resumed')
      log('agent', `agent ${ev.blue_id} resumed`)
    },
    agent_event(ev) {
      const kind = String(ev.kind ?? '')
      if (kind === 'tool_call') {
        const name = String(
          (ev.data as { name?: string } | undefined)?.name ?? 'tool'
        )
        log('agent', `${ev.blue_id}: ${name}`)
      } else if (kind === 'permission_request') {
        useUiStore().toast(
          `Agent ${ev.blue_id} asks for permission`,
          'info'
        )
      } else if (kind === 'permission_resolved') {
        useAgentsStore().refresh()
      }
    },
    agent_finished: onAgentEnded,
    agent_interrupted: onAgentEnded,
    agent_leftover_processes(ev) {
      // The sidecar's post-turn sweep found dev-server-shaped strays
      // — into the notifications drawer (with the kill action) +
      // a toast.
      const procs =
        (ev.processes as LeftoverProcess[] | undefined) ?? []
      const n = procs.length
      const label = `${n} leftover process${n === 1 ? '' : 'es'}`
      const ports = procs
        .flatMap((p) => p.ports ?? [])
        .filter((v, i, a) => a.indexOf(v) === i)
      useNotificationsStore().push({
        type: 'agent_leftover_processes',
        title: `${ev.blue_id} left ${label}`,
        detail: ports.length
          ? `listening on ${ports.map((p) => `:${p}`).join(', ')}`
          : undefined,
        project: (ev.project as string | undefined) ?? undefined,
        blueId: String(ev.blue_id ?? ''),
        agentUser: String(ev.agent_user ?? ''),
        scope: String(ev.scope ?? ''),
        processes: procs,
      })
      useUiStore().toast(`Agent ${ev.blue_id}: ${label}`, 'info')
      log('agent', `agent ${ev.blue_id} ${label}`)
    },
    agent_permission(ev) {
      invalidate('agent_permission')
      log('agent', `agent ${ev.blue_id} waiting for permission`)
    },
    agent_notify_changed(ev) {
      useAgentChatsStore().applyNotify(
        String(ev.blue_id ?? ''),
        Boolean(ev.notify)
      )
    },
    plan_queue_changed() {
      invalidate('plan_queue_changed')
    },
    checkout_claim_changed() {
      invalidate('checkout_claim_changed')
    },
    bookmarks_changed() {
      useBookmarksStore().notifyChanged()
    },
  }

  function onLive(ev: BusEvent) {
    const chat = useChatStore()
    const convs = useConversationsStore()

    const turnId = ev.turn_id ? String(ev.turn_id) : null

    // Per-conversation turn/queue bookkeeping — for every ref, before
    // the foreign-ref filter (the drawer shows busy/queued rows).
    if (ev.type === 'turn_queued') {
      if (turnId) {
        // It waited in a queue: even once its turn runs it never
        // preempts speech already playing.
        turns.noteQueued(turnId)
        chat.markQueued(turnId)
      }
      if (turnId && ev.ref) {
        convs.addQueued(String(ev.ref), {
          turn_id: turnId,
          text: String(ev.text ?? ''),
          source: ev.source as string | undefined,
          source_kind: ev.source_kind,
          mentions: Array.isArray(ev.mentions)
            ? (ev.mentions as FileMention[])
            : undefined,
        })
      }
      return
    }
    // A queued prompt was dropped (`unqueue`) or folded into a batch
    // turn (`turn_end {merged}`): out of the drawer's queue and, in
    // the conversation on screen, off the chat. Its closing turn_end
    // never reaches the normal turn_end path — the turn it waited
    // behind is still running (and for `merged`, it IS the merged
    // turn, not one of its own).
    if (
      ev.type === 'turn_unqueued' ||
      (ev.type === 'turn_end' && (ev.unqueued || ev.merged))
    ) {
      if (turnId) {
        convs.dropQueued(turnId)
        // Own forwarded takes keep their bookkeeping even when the
        // closing event belongs to a background conversation.
        if (
          !ev.ref ||
          ev.ref === chat.conversationRef ||
          chat.isOwnTurn(turnId)
        ) {
          if (ev.type === 'turn_end') chat.apply(ev, true)
          else chat.dropQueuedTurn(turnId)
        }
        turns.forgetTurn(turnId)
      }
      return
    }
    // Every server turn opens with a speech_assign naming its ref —
    // that (not a bare stored event) is what makes a foreign-ref turn
    // a known background turn below.
    if (turnId && ev.type === 'speech_assign') {
      convs.turnStarted(turnId, (ev.ref as string | undefined) ?? chat.conversationRef ?? undefined)
      chat.unqueue(turnId)
    }
    if (turnId && (ev.type === 'user_message' || ev.type === 'event_message')) {
      convs.dropQueued(turnId)
      chat.unqueue(turnId)
    }
    const endedRef = turnId && ev.type === 'turn_end' ? convs.turnEnded(turnId) : undefined

    // An event for another conversation: a turn running there in the
    // background (we know its turn, it's bound to that ref) is simply
    // not rendered here. Coupled, anything else means the live switch
    // was missed — go stale and revalidate over REST instead of
    // silently dropping forever (conversation_changed / _titled name
    // other refs on purpose; they're not stored kinds). Decoupled,
    // other refs are ordinary background traffic: dropped here, their
    // conversation shows them when opened.
    if (
      (STORED_KINDS.has(ev.type) ||
        ev.type === 'agent_chunk' ||
        ev.type === 'message_end') &&
      ev.ref &&
      chat.conversationRef &&
      ev.ref !== chat.conversationRef
    ) {
      const ref = String(ev.ref)
      if (turnId && (convs.turnRefs.get(turnId) === ref || endedRef === ref)) {
        onBackground(ev, ref)
      } else if (STORED_KINDS.has(ev.type) && !convs.decoupled) {
        focus.requestRevalidate(`event for ${ref}`)
      }
      return
    }

    handlers[ev.type]?.(ev, turnId)
  }

  function start() {
    if (conn) return
    conn = connectEvents(onEvent, (c) => {
      connected.value = c
      if (!c) {
        // The catch-up on the next hello_ack brings what we miss;
        // only what is playing now stops with the link.
        const speech = useSpeech()
        if (speech.busy()) speech.stop()
        turns.resetSpoken()
        buffer = []
      }
    }, () => useConversationsStore().pinnedRef)
  }

  /** Drop the socket and re-dial — used after the user updates the
   * stored credentials so the next handshake carries them. */
  function reconnect() {
    conn?.disconnect()
    conn = null
    start()
  }

  return {
    connected,
    macRecording,
    webClients,
    feed,
    log,
    start,
    reconnect,
    isSyncing: () => buffer !== null,
    focusOn: focus.focusOn,
    focusFallback: focus.focusFallback,
    setDecoupled: focus.setDecoupled,
    clientId: busClientId,
  }
})
