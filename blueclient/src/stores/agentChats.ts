import { defineStore } from 'pinia'
import { computed, reactive, ref } from 'vue'
import { agent } from '../services/api'
import { runWithToast } from '../composables/runWithToast'
import { agentOpKey, useAgentsStore } from './agents'
import { planDisplayName, usePlansStore } from './plans'
import { useConversationsStore } from './conversations'
import { useSettingsStore } from './settings'
import { useUiStore } from './ui'
import type { AgentFrame } from '../types'

export interface AgentChat {
  /** blue_id — also the ref the /agents/sessions endpoints resolve. */
  ref: string
  blueId: string
  title: string
  agent: string
  project: string
  /** Secretary conversation that dispatched the plan, if known. */
  conversation: AgentOrigin | null
  /** Effective model; null when unknown or not reported. */
  model: string | null
  /** A set-model request is in flight. */
  switchingModel: boolean
  /** Contiguous ascending frame window currently loaded. */
  frames: AgentFrame[]
  oldestSeq: number | null
  hasMore: boolean
  /** Highest seq seen — the forward-poll cursor. */
  lastSeq: number
  loadingOlder: boolean
  sending: boolean
  /** Initial tail page loaded — polls stay quiet until then so the
   * first `since=0` fetch can't pull the whole journal unbounded. */
  ready: boolean
  /** New frames arrived while this chat wasn't the active view. */
  unread: boolean
  /** Turn ends reach the secretary as automated turns — the header's
   * bell toggles it server-side. */
  notify: boolean
}

export interface AgentOrigin {
  ref: string
  title: string | null
}

export interface AgentChatRef {
  blue_id: string
  agent?: string | null
  project?: string | null
  title?: string | null
  name?: string | null
  plan_path?: string | null
  conversation?: AgentOrigin | null
  model?: string | null
  notify?: boolean
}

const TAIL_LIMIT = 100
const PAGE_LIMIT = 150
const POLL_MS = 2500

function titleOf(s: AgentChatRef): string {
  return (
    (s.plan_path ? planDisplayName(s.plan_path) : '') ||
    s.name ||
    s.title ||
    s.blue_id
  )
}

/** Open coding-agent chats: journal tail loading, backward paging
 * and live polling. */
export const useAgentChatsStore = defineStore('agentChats', () => {
  const chats = ref<AgentChat[]>([])
  const activeRef = ref<string | null>(null)
  const ui = useUiStore()
  const plans = usePlansStore()
  const convs = useConversationsStore()
  const agents = useAgentsStore()
  const settings = useSettingsStore()
  const polling = new Set<string>()
  let timer: ReturnType<typeof setInterval> | null = null

  const activeChat = computed(
    () => chats.value.find((c) => c.ref === activeRef.value) ?? null
  )

  /** Owning conversation: the server's answer, else the plan group
   * holding a draft with the same filename (the journal may carry the
   * checkout's copy of the plan). */
  function originOf(s: AgentChatRef): AgentOrigin | null {
    if (s.conversation) return s.conversation
    const name = s.plan_path?.split('/').pop()
    if (!name) return null
    const g = plans.groups.find(
      (g) => g.ref && g.plans.some((p) => p.path.split('/').pop() === name)
    )
    return g?.ref ? { ref: g.ref, title: g.label } : null
  }

  /** Jump to the conversation that dispatched this chat's plan:
   * resumed on the secretary stage. In stage mode that means handing
   * the stage back; in drawer mode the column stays open beside it. */
  async function openOrigin(o: AgentOrigin) {
    if (settings.agentChatStage) activateSecretary()
    if (convs.current?.ref === o.ref) return
    // The bus's conversation_changed switches the chat; the tracked
    // resume reports its own outcome.
    await convs.resume(o.ref)
  }

  function ensurePolling() {
    if (timer) return
    timer = setInterval(() => void tick(), POLL_MS)
  }

  // Returning to the tab kicks an immediate catch-up poll instead of
  // waiting out the interval.
  if (typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', () => {
      if (!document.hidden) void tick()
    })
  }

  function isActive(chat: AgentChat) {
    return chat.ref === activeRef.value
  }

  function resetCursors(chat: AgentChat) {
    chat.oldestSeq = chat.frames.length ? chat.frames[0].seq : null
    chat.lastSeq = chat.frames.length
      ? chat.frames[chat.frames.length - 1].seq
      : 0
    chat.hasMore = (chat.oldestSeq ?? 1) > 1
  }

  async function loadInitial(chat: AgentChat) {
    try {
      const res = await agent.agentEvents(chat.ref, {
        since: 0,
        limit: TAIL_LIMIT,
      })
      // A poll may have appended meanwhile — merge by seq.
      const bySeq = new Map(chat.frames.map((f) => [f.seq, f]))
      for (const f of res.events) bySeq.set(f.seq, f)
      chat.frames = [...bySeq.values()].sort((a, b) => a.seq - b.seq)
      resetCursors(chat)
    } catch (e) {
      ui.toast(`History failed: ${e}`, 'error')
    } finally {
      chat.ready = true
    }
  }

  async function pollChat(chat: AgentChat) {
    if (!chat.ready || polling.has(chat.ref)) return
    polling.add(chat.ref)
    try {
      const res = await agent.agentEvents(chat.ref, {
        since: chat.lastSeq,
      })
      const fresh = res.events.filter((f) => f.seq > chat.lastSeq)
      if (!fresh.length) return
      fresh.sort((a, b) => a.seq - b.seq)
      chat.frames.push(...fresh)
      chat.lastSeq = fresh[fresh.length - 1].seq
      if (!isActive(chat)) chat.unread = true
    } catch {
      // Transient sidecar hiccup — the next tick retries.
    } finally {
      polling.delete(chat.ref)
    }
  }

  async function tick() {
    if (typeof document !== 'undefined' && document.hidden) return
    await Promise.allSettled(chats.value.map((c) => pollChat(c)))
  }

  async function loadOlder(chat: AgentChat) {
    if (chat.loadingOlder || !chat.hasMore || chat.oldestSeq == null) {
      return
    }
    chat.loadingOlder = true
    try {
      const res = await agent.agentEvents(chat.ref, {
        before_seq: chat.oldestSeq,
        limit: PAGE_LIMIT,
      })
      const older = res.events.filter(
        (f) => chat.oldestSeq != null && f.seq < chat.oldestSeq
      )
      if (older.length) {
        older.sort((a, b) => a.seq - b.seq)
        chat.frames.unshift(...older)
        chat.oldestSeq = older[0].seq
      }
      chat.hasMore = (chat.oldestSeq ?? 1) > 1
    } catch (e) {
      ui.toast(`Older history failed: ${e}`, 'error')
    } finally {
      chat.loadingOlder = false
    }
  }

  /** Switch the stage's active chat. */
  function setActive(ref: string | null) {
    activeRef.value = ref
  }

  function openChat(s: AgentChatRef) {
    let chat = chats.value.find((c) => c.ref === s.blue_id)
    if (!chat) {
      // reactive() so loadInitial's mutations notify the UI — a plain
      // object pushed into the ref array would bypass reactivity and
      // leave the view stuck on "Loading history…".
      chat = reactive<AgentChat>({
        ref: s.blue_id,
        blueId: s.blue_id,
        title: titleOf(s),
        agent: s.agent || 'agent',
        project: s.project || '',
        conversation: originOf(s),
        model: s.model ?? null,
        switchingModel: false,
        frames: [],
        oldestSeq: null,
        hasMore: false,
        lastSeq: 0,
        loadingOlder: false,
        sending: false,
        ready: false,
        unread: false,
        notify: s.notify ?? true,
      })
      chats.value.push(chat)
      ensurePolling()
      void loadInitial(chat)
      void loadModel(chat)
    } else {
      if (!chat.conversation) chat.conversation = originOf(s)
      if (s.notify !== undefined) chat.notify = s.notify
    }
    setActive(chat.ref)
    chat.unread = false
    void pollChat(chat)
  }

  function activate(ref: string) {
    const chat = chats.value.find((c) => c.ref === ref)
    if (!chat) return
    setActive(ref)
    chat.unread = false
    ui.unreadSecretary = false
    void pollChat(chat)
  }

  /** Console-opener contract shared by every drawer surface: a second
   * click on the open chat's opener hides it back to the secretary
   * stage (the chat stays tracked in the rail); any other ref opens
   * or switches to it. Returns whether a chat is left active — a
   * hide-click while browsing keeps the caller's drawer open. */
  function toggleChat(s: AgentChatRef): boolean {
    if (activeRef.value === s.blue_id) {
      activateSecretary()
      return false
    }
    openChat(s)
    return true
  }

  /** Back to the secretary stage — the chat stays open in the rail. */
  function activateSecretary() {
    setActive(null)
    ui.unreadSecretary = false
  }

  function closeChat(ref: string) {
    const i = chats.value.findIndex((c) => c.ref === ref)
    if (i < 0) return
    chats.value.splice(i, 1)
    if (activeRef.value === ref) setActive(null)
    if (!chats.value.length && timer) {
      clearInterval(timer)
      timer = null
    }
  }

  function closeActive() {
    if (activeRef.value) closeChat(activeRef.value)
  }

  async function send(chat: AgentChat, text: string) {
    const t = text.trim()
    if (!t || chat.sending) return
    chat.sending = true
    try {
      await agent.agentMessage(chat.ref, t)
      await pollChat(chat) // pick up the user_message frame quickly
    } catch (e) {
      ui.toast(`Send failed: ${e}`, 'error')
    } finally {
      chat.sending = false
    }
  }

  /** Session detail carries the effective model and the notify flag
   * (refs opened from a plan chip don't); the catalog feeds the
   * header's picker. */
  async function loadModel(chat: AgentChat) {
    void agents.refreshModels()
    try {
      const s = await agent.agentSession(chat.ref)
      if (s.model !== undefined && !chat.switchingModel) {
        chat.model = s.model ?? null
      }
      if (s.notify !== undefined) chat.notify = s.notify
    } catch {
      // Older server / transient — the header just omits the model.
    }
  }

  /** Sync the flag from a payload or `agent_notify_changed` — the
   * open chat and the Agents drawer row share it. */
  function applyNotify(ref: string, notify: boolean) {
    const chat = chats.value.find((c) => c.ref === ref)
    if (chat) chat.notify = notify
    const s = agents.items.find((x) => x.blue_id === ref)
    if (s) s.notify = notify
  }

  /** Explicit per-session secretary-notification toggle: muted
   * sessions still record their turn-end note but skip the
   * secretary's automated turn. */
  async function setNotify(chat: AgentChat, on: boolean) {
    await runWithToast(async () => {
      await agent.agentNotify(chat.ref, on)
      applyNotify(chat.ref, on)
    }, 'Notify toggle')
  }

  async function setModel(chat: AgentChat, model: string) {
    if (chat.switchingModel || model === chat.model) return
    chat.switchingModel = true
    try {
      const res = await ui.track(agents.setModel(chat.ref, model), {
        pending: `Switching model…`,
        ok: (r) =>
          r.applied === 'reconnect'
            ? `Model → ${r.model ?? model} (session reconnected)`
            : `Model → ${r.model ?? model}`,
        title: `Model switch on ${chat.blueId}`,
        key: agentOpKey(chat.ref),
        refs: { blueId: chat.blueId },
      })
      if (!res) return
      chat.model = res.model ?? model
    } finally {
      chat.switchingModel = false
    }
  }

  async function interrupt(chat: AgentChat) {
    await ui.track(agent.agentInterrupt(chat.ref), {
      pending: `Interrupting ${chat.blueId}…`,
      ok: `Interrupted ${chat.blueId}`,
      title: `Interrupt ${chat.blueId}`,
      key: agentOpKey(chat.ref),
      refs: { blueId: chat.blueId },
    })
  }

  return {
    chats,
    activeRef,
    activeChat,
    openChat,
    toggleChat,
    activate,
    activateSecretary,
    closeChat,
    closeActive,
    openOrigin,
    loadOlder,
    send,
    interrupt,
    setModel,
    setNotify,
    applyNotify,
  }
})
