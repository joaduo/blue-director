import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import { agent } from '../services/api'
import { idMs } from '../services/ws'
import type { AgentFrame, BusEvent, MergeOfferEntry } from '../types'

const TAIL_LIMIT = 100
const PAGE_LIMIT = 150

/** Stored non-journal records that also render on the stage —
 * notices, automation/event notes and the secretary's tool calls.
 * `user_message`/`agent_message`/`turn_end` are deliberately absent:
 * the journal frames of the same turn already render them. */
const RECORD_KINDS = [
  'notice',
  'event_message',
  'tool_call',
  'tool_result',
]
const FETCH_KINDS = ['journal', 'merge_offer', ...RECORD_KINDS]

/** Journal frames of the secretary's agent (tool calls, thoughts,
 * turn results) for the detailed stage view when the backend is
 * blue-agent. They arrive as stored `journal` bus events: the latest
 * page from REST, then live from the socket (no polling). */
export const useSecretaryFramesStore = defineStore(
  'secretaryFrames',
  () => {
    const frames = ref<AgentFrame[]>([])
    /** Stored `merge_offer` records — not journal frames, but they
     * render inline in the same list at their event timestamp. */
    const offers = ref<MergeOfferEntry[]>([])
    /** Stored `RECORD_KINDS` bus events — interleaved on the stage at
     * their event timestamp by `withSecretaryRecords`. */
    const records = ref<BusEvent[]>([])
    const blueId = ref<string | null>(null)
    const backend = ref<string | null>(null)
    const agentKind = ref<string | null>(null)
    /** The conversation's model (null = the agent's default). */
    const model = ref<string | null>(null)
    /** What a new conversation gets (config defaults). */
    const defaultAgent = ref<string | null>(null)
    const defaultModel = ref<string | null>(null)
    const hasMore = ref(false)
    const loadingOlder = ref(false)
    /** Latest page loaded. */
    const ready = ref(false)
    /** Journal view iff the conversation's backend family is journal. */
    const active = computed(() => backend.value === 'blue-agent')
    let ref_: string | null = null
    let oldestId: number | null = null
    const seen = new Set<number>()
    let generation = 0

    function reset() {
      frames.value = []
      offers.value = []
      records.value = []
      hasMore.value = false
      loadingOlder.value = false
      ready.value = false
      oldestId = null
      seen.clear()
      generation++
    }

    /** Conversation binding from the bus snapshot or
     * conversation_changed. A new conversation reloads the tail. */
    function setBinding(b: {
      ref: string | null
      blueId: string | null
      backend: string | null
      agent: string | null
      model?: string | null
      defaultAgent?: string | null
      defaultModel?: string | null
    }) {
      blueId.value = b.blueId
      backend.value = b.backend
      agentKind.value = b.agent
      model.value = b.model ?? null
      if (b.defaultAgent !== undefined) defaultAgent.value = b.defaultAgent
      if (b.defaultModel !== undefined) defaultModel.value = b.defaultModel
      if (b.ref !== ref_) {
        ref_ = b.ref
        reset()
        if (b.ref) void loadLatest()
      }
    }

    function frameOf(ev: BusEvent): AgentFrame | null {
      const f = ev.frame as AgentFrame | undefined
      if (!f || typeof f.seq !== 'number') return null
      const source = ev.source as string | undefined
      return { ...f, eventId: ev.id, ...(source ? { source } : {}) }
    }

    function insert(evs: BusEvent[], atStart: boolean) {
      const fresh: AgentFrame[] = []
      const freshOffers: MergeOfferEntry[] = []
      const freshRecords: BusEvent[] = []
      for (const ev of evs) {
        if (seen.has(ev.id)) continue
        seen.add(ev.id)
        if (RECORD_KINDS.includes(ev.type)) {
          freshRecords.push(ev)
          continue
        }
        if (ev.type === 'merge_offer') {
          freshOffers.push({
            key: `mo${ev.id}`,
            ts: idMs(ev.id) / 1000,
            offer: {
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
          continue
        }
        const f = frameOf(ev)
        if (f) fresh.push(f)
      }
      if (fresh.length)
        frames.value = atStart
          ? [...fresh, ...frames.value]
          : [...frames.value, ...fresh]
      if (freshOffers.length)
        offers.value = atStart
          ? [...freshOffers, ...offers.value]
          : [...offers.value, ...freshOffers]
      if (freshRecords.length)
        records.value = atStart
          ? [...freshRecords, ...records.value]
          : [...records.value, ...freshRecords]
    }

    async function loadLatest() {
      const ref = ref_
      if (!ref) return
      const gen = generation
      try {
        const res = await agent.events(ref, {
          limit: TAIL_LIMIT,
          kinds: FETCH_KINDS,
        })
        if (gen !== generation) return
        insert(res.events, true)
        hasMore.value = res.has_more
        if (res.events.length) oldestId = res.events[0].id
      } finally {
        if (gen === generation) ready.value = true
      }
    }

    /** Catch up after a socket drop. */
    async function catchUp() {
      const ref = ref_
      if (!ref || !ready.value) return
      const gen = generation
      const last = Math.max(0, ...seen)
      const res = await agent.events(ref, {
        after: last,
        limit: 1000,
        kinds: FETCH_KINDS,
      })
      if (gen === generation) insert(res.events, false)
    }

    /** A live `journal` event. */
    function onEvent(ev: BusEvent) {
      if (ev.ref && ev.ref !== ref_) return
      insert([ev], false)
    }

    async function loadOlder() {
      const ref = ref_
      if (!ref || loadingOlder.value || !hasMore.value || oldestId == null) return
      loadingOlder.value = true
      const gen = generation
      try {
        const res = await agent.events(ref, {
          before: oldestId,
          limit: PAGE_LIMIT,
          kinds: FETCH_KINDS,
        })
        if (gen !== generation) return
        insert(res.events, true)
        hasMore.value = res.has_more
        if (res.events.length) oldestId = res.events[0].id
      } finally {
        loadingOlder.value = false
      }
    }

    /** Wait until the stored event `eventId` is loaded — waits out an
     * in-flight conversation switch (the binding lands after a resume)
     * and pages back through older events until it turns up. Bookmark
     * jumps use it to reach bubbles outside the loaded window; false
     * = the event isn't in this conversation (or the wait timed out). */
    async function ensureEvent(
      eventId: number,
      targetRef?: string
    ): Promise<boolean> {
      const deadline = Date.now() + 15000
      while (Date.now() < deadline) {
        if (targetRef && ref_ !== targetRef) {
          await new Promise((r) => setTimeout(r, 50))
          continue
        }
        if (!ready.value) {
          await new Promise((r) => setTimeout(r, 50))
          continue
        }
        if (seen.has(eventId)) return true
        if (!hasMore.value) return false
        await loadOlder()
      }
      return false
    }

    return {
      frames,
      offers,
      records,
      blueId,
      backend,
      agent: agentKind,
      model,
      defaultAgent,
      defaultModel,
      active,
      ready,
      hasMore,
      loadingOlder,
      reset,
      setBinding,
      catchUp,
      onEvent,
      loadOlder,
      ensureEvent,
    }
  }
)
