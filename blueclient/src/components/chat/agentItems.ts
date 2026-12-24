import { idMs } from '../../services/ws'
import type {
  AgentFrame,
  BusEvent,
  FileMention,
  MergeOfferEntry,
} from '../../types'

/** Render-ready items produced from a contiguous window of journal
 * frames. `tool` pairs a tool_call with its tool_result (matched by
 * `tool_call_id`); orphans render standalone. */
export type AgentItem =
  | {
      t: 'user'
      key: string
      seq: number
      ts: number
      text: string
      source?: string
      /** Structured file mentions of the prompt — chip row on the
       * bubble. */
      mentions?: FileMention[]
      /** The stored bus event the frame rode on — the bookmark
       * anchor. Absent on sidecar-journal reads (agent chats). */
      eventId?: number
    }
  | {
      t: 'assistant'
      key: string
      seq: number
      ts: number
      text: string
      /** A ``__QUIET__``/``__WAIT_ON__`` message — stored and shown,
       * never spoken (mirrors the secretary's directive split). */
      quiet?: boolean
      eventId?: number
    }
  | { t: 'thought'; key: string; seq: number; ts: number; text: string }
  | {
      t: 'tool'
      key: string
      seq: number
      ts: number
      name: string
      title?: string
      input?: unknown
      content?: string
      isError: boolean
      pending: boolean
    }
  | {
      t: 'system'
      key: string
      seq: number
      ts: number
      text: string
      tone: 'muted' | 'error' | 'warn'
      /** Turn-terminal rows (`turn_result`/`error`/`interrupted`) —
       * they break a collapsible detail run instead of joining it. */
      terminal?: boolean
      /** Work-line letter contribution (`P` for permission_request). */
      letter?: string
    }
  | {
      t: 'merge'
      key: string
      seq: number
      ts: number
      offer: MergeOfferEntry['offer']
    }
  | {
      t: 'group'
      key: string
      seq: number
      ts: number
      /** Original members, in order — rendered verbatim when the
       * group is expanded. */
      items: AgentItem[]
      /** Per-event letter string (BlueSmart work-line alphabet),
       * capped at `MAX_PROGRESS_LETTERS`. */
      letters: string
      /** Any member tool still awaiting its result. */
      pending: boolean
    }

function str(v: unknown): string {
  return typeof v === 'string' ? v : v == null ? '' : String(v)
}

function preview(v: unknown, n = 160): string {
  const s = str(v)
  return s.length > n ? s.slice(0, n) + '…' : s
}

/** Marker the secretary prepends to the first user message of a
 * conversation resumed without a bound agent session
 * (`_agent_chat_primer`): transcript note + the real text in a single
 * journal `user_message` frame. The bounded lazy match fails open —
 * a format drift renders the whole frame as a user bubble instead of
 * swallowing the message. */
const PRIMER_RE =
  /^\[System note: this conversation continues[\s\S]{0,20000}?Reply only to what follows\.\]\n?/

/** Trailing secretary notes appended to the prompt (`\n\n[System
 * note: ...]` — e.g. the on-call decision prompt): prompt scaffolding,
 * never user-visible content. */
const TRAILING_NOTE_RE = /\n\n\[System note:[\s\S]*$/

/** Everything a mapper needs beyond the frame itself: `results`
 * pairs a tool_call with its tool_result (matched by
 * `tool_call_id`), `callIds` marks which calls exist so a matched
 * result doesn't render twice. */
interface MapperCtx {
  results: Map<string, AgentFrame>
  callIds: Set<string>
}

/** Stable row key — the bus event id when the frame rode a bus event
 * (unique across agent sessions, whose journal `seq` restarts), else
 * the journal seq (direct sidecar reads: unique within one session). */
function itemKey(prefix: string, f: AgentFrame): string {
  return `${prefix}${f.eventId ?? f.seq}`
}

/** One frame → zero or more render items (a primer yields the muted
 * marker + the user's real text; a swallowed `__QUIET__` or a paired
 * tool_result yields none). */
type FrameMapper = (f: AgentFrame, ctx: MapperCtx) => AgentItem[]

/** user_message — the resume-context primer is machinery, not a user
 * turn: collapse it to a muted marker, but keep the user's real text
 * that trails the primer in the same frame. */
const mapUserMessage: FrameMapper = (f) => {
  const seq = f.seq
  const text = str(f.data?.text).replace(TRAILING_NOTE_RE, '')
  const mentions = Array.isArray(f.data?.mentions)
    ? (f.data.mentions as FileMention[])
    : undefined
  const primer = text.match(PRIMER_RE)
  if (primer) {
    const rest = text.slice(primer[0].length)
    return [
      { t: 'system', key: itemKey('s', f), seq, ts: f.ts, text: 'context transcript primed', tone: 'muted' },
      ...(rest.trim()
        ? [{ t: 'user', key: itemKey('u', f), seq, ts: f.ts, text: rest, source: f.source, eventId: f.eventId, mentions } as AgentItem]
        : []),
    ]
  }
  return [{ t: 'user', key: itemKey('u', f), seq, ts: f.ts, text, source: f.source, eventId: f.eventId, mentions }]
}

/** message — journal frames carry the raw agent text; directives are
 * classified secretary-side, so mirror that split here: a `__QUIET__`
 * message renders quiet (token stripped); the bare sentinel is
 * swallowed like the records path does. */
const mapMessage: FrameMapper = (f) => {
  const seq = f.seq
  const raw = str(f.data?.text).trim()
  if (raw === '__QUIET__') return []
  const quiet = raw.startsWith('__QUIET__') || raw.startsWith('__WAIT_ON__')
  return [{
    t: 'assistant',
    key: itemKey('a', f),
    seq,
    ts: f.ts,
    text: raw.startsWith('__QUIET__') ? raw.slice('__QUIET__'.length).trim() : str(f.data?.text),
    ...(quiet ? { quiet: true } : {}),
    eventId: f.eventId,
  }]
}

const mapThought: FrameMapper = (f) => [
  { t: 'thought', key: itemKey('t', f), seq: f.seq, ts: f.ts, text: str(f.data?.text) },
]

const mapToolCall: FrameMapper = (f, ctx) => {
  const d = f.data ?? {}
  const id = str(d.tool_call_id)
  const res = id ? ctx.results.get(id) : undefined
  return [{
    t: 'tool',
    key: itemKey('tc', f),
    seq: f.seq,
    ts: f.ts,
    name: str(d.name) || str(d.title) || 'tool',
    title: d.title ? str(d.title) : undefined,
    input: d.input,
    content: res ? str(res.data?.content) || undefined : undefined,
    isError: res ? Boolean(res.data?.is_error) : false,
    pending: !res,
  }]
}

const mapToolResult: FrameMapper = (f, ctx) => {
  const d = f.data ?? {}
  const id = str(d.tool_call_id)
  if (id && ctx.callIds.has(id)) return [] // rendered with its call
  return [{
    t: 'tool',
    key: itemKey('tr', f),
    seq: f.seq,
    ts: f.ts,
    name: 'tool_result',
    content: str(d.content) || undefined,
    isError: Boolean(d.is_error),
    pending: false,
  }]
}

const mapTurnResult: FrameMapper = (f) => {
  const d = f.data ?? {}
  const dur = typeof d.duration_ms === 'number' ? `${Math.round(d.duration_ms / 1000)}s` : ''
  const usage = (d.usage_norm ?? d.usage) as Record<string, unknown> | undefined
  const tok = usage && typeof usage === 'object' ? (usage.total_tokens ?? usage.totalTokens) : undefined
  const bits = [str(d.stop_reason) || 'finished', dur, tok != null ? `${tok} tok` : ''].filter(Boolean)
  return [{
    t: 'system',
    key: itemKey('s', f),
    seq: f.seq,
    ts: f.ts,
    text: `Turn ${bits.join(' · ')}`,
    tone: 'muted',
    terminal: true,
  }]
}

const mapError: FrameMapper = (f) => [{
  t: 'system',
  key: itemKey('s', f),
  seq: f.seq,
  ts: f.ts,
  text: `Error: ${str(f.data?.message) || 'unknown'}`,
  tone: 'error',
  terminal: true,
}]

const mapInterrupted: FrameMapper = (f) => [{
  t: 'system',
  key: itemKey('s', f),
  seq: f.seq,
  ts: f.ts,
  text: 'Turn interrupted',
  tone: 'warn',
  terminal: true,
}]

const mapPermissionRequest: FrameMapper = (f) => [{
  t: 'system',
  key: itemKey('s', f),
  seq: f.seq,
  ts: f.ts,
  text: `Permission requested: ${str(f.data?.tool_name) || 'tool'} — ${preview(f.data?.description, 120)}`,
  tone: 'warn',
  letter: 'P',
}]

const mapPermissionResolved: FrameMapper = (f) => [{
  t: 'system',
  key: itemKey('s', f),
  seq: f.seq,
  ts: f.ts,
  text: `Permission ${str(f.data?.decision) || 'resolved'}`,
  tone: 'muted',
}]

const mapLifecycle: FrameMapper = (f) => {
  const d = f.data ?? {}
  const ok = !d.error && (d.rc === 0 || d.rc == null)
  return [{
    t: 'system',
    key: itemKey('s', f),
    seq: f.seq,
    ts: f.ts,
    text: `setup ${str(d.phase) || ''}/${str(d.step) || ''}${ok ? '' : ` — ${preview(d.error, 120)}`}`,
    tone: ok ? 'muted' : 'warn',
  }]
}

const mapUnknown: FrameMapper = (f) => [{
  t: 'system',
  key: itemKey('s', f),
  seq: f.seq,
  ts: f.ts,
  text: `${f.kind}: ${preview(JSON.stringify(f.data ?? {}), 120)}`,
  tone: 'muted',
}]

/** Frame kind → its mapper; a new journal kind registers one line. */
const FRAME_MAPPERS: Record<string, FrameMapper> = {
  user_message: mapUserMessage,
  message: mapMessage,
  thought: mapThought,
  tool_call: mapToolCall,
  tool_result: mapToolResult,
  turn_result: mapTurnResult,
  error: mapError,
  interrupted: mapInterrupted,
  permission_request: mapPermissionRequest,
  permission_resolved: mapPermissionResolved,
  lifecycle: mapLifecycle,
}

export function groupAgentFrames(frames: AgentFrame[]): AgentItem[] {
  const results = new Map<string, AgentFrame>()
  const callIds = new Set<string>()
  for (const f of frames) {
    const id = str(f.data?.tool_call_id)
    if (f.kind === 'tool_call' && id) callIds.add(id)
    if (f.kind === 'tool_result' && id) results.set(id, f)
  }

  const ctx: MapperCtx = { results, callIds }
  const items: AgentItem[] = []
  for (const f of frames) items.push(...(FRAME_MAPPERS[f.kind] ?? mapUnknown)(f, ctx))
  return items
}

/** Interleave stored `merge_offer` entries into the grouped journal
 * items at their event timestamp — the bubble sits exactly where the
 * finish notification landed, not appended at the end. Items arrive
 * in journal order (≈ ts order); each offer splices before the first
 * item newer than it. */
export function withMergeOffers(
  items: AgentItem[],
  offers: MergeOfferEntry[]
): AgentItem[] {
  if (!offers.length) return items
  const out = [...items]
  for (const o of offers) {
    const item: AgentItem = {
      t: 'merge',
      key: o.key,
      seq: 0,
      ts: o.ts,
      offer: o.offer,
    }
    const idx = out.findIndex((it) => it.ts > o.ts)
    if (idx === -1) out.push(item)
    else out.splice(idx, 0, item)
  }
  return out
}

/** Interleave stored non-journal bus records (`secretaryFrames.records`
 * — notices, event notes, secretary tool calls) into the stage items
 * at their event timestamps, like `withMergeOffers`. Tool calls pair
 * with their stored `tool_result` by `call_id`. */
export function withSecretaryRecords(
  items: AgentItem[],
  records: BusEvent[]
): AgentItem[] {
  if (!records.length) return items
  const toolResults = new Map<string, BusEvent>()
  for (const ev of records) {
    if (ev.type === 'tool_result' && ev.call_id != null) {
      toolResults.set(String(ev.call_id), ev)
    }
  }
  const out = [...items]
  for (const ev of records) {
    const ts = idMs(ev.id) / 1000
    const key = `r${ev.id}`
    let item: AgentItem | null = null
    switch (ev.type) {
      case 'notice':
      case 'event_message':
        item = {
          t: 'system',
          key,
          seq: 0,
          ts,
          text: str(ev.text),
          tone: 'muted',
        }
        break
      case 'tool_call': {
        const res = toolResults.get(String(ev.call_id ?? ''))
        item = {
          t: 'tool',
          key,
          seq: 0,
          ts,
          name: str(ev.name) || 'tool',
          input: ev.args,
          content: res
            ? preview(JSON.stringify(res.response ?? res.text ?? ''), 400)
            : undefined,
          isError: false,
          pending: !res,
        }
        break
      }
      case 'tool_result': {
        // Rendered with its call; an orphan (call before the window)
        // still shows its own row.
        if (toolResults.get(String(ev.call_id ?? '')) === ev) {
          const callSeen = records.some(
            (o) =>
              o.type === 'tool_call' &&
              String(o.call_id ?? '') === String(ev.call_id ?? '')
          )
          if (callSeen) break
        }
        item = {
          t: 'tool',
          key,
          seq: 0,
          ts,
          name: str(ev.name) || 'tool_result',
          content: preview(JSON.stringify(ev.response ?? ''), 400),
          isError: false,
          pending: false,
        }
        break
      }
      default:
        item = {
          t: 'system',
          key,
          seq: 0,
          ts,
          text: `${ev.type}: ${preview(JSON.stringify(ev), 120)}`,
          tone: 'muted',
        }
    }
    if (!item) continue
    const idx = out.findIndex((it) => it.ts > ts)
    if (idx === -1) out.push(item)
    else out.splice(idx, 0, item)
  }
  return out
}

/* -- collapsible detail runs -------------------------------------------------
 * The work-line letter alphabet is ported from BlueSmart
 * (`blue-smart/.../blue/BlueChat.kt`): T thought · C command · E edit ·
 * W web · R read · P permission wait. */

const EDIT_TOOLS = new Set([
  'edit',
  'write',
  'multiedit',
  'notebook_edit',
  'notebookedit',
  'apply_patch',
  'str_replace',
  'delete',
  'move',
])
const WEB_TOOLS = new Set([
  'web_search',
  'websearch',
  'web_fetch',
  'webfetch',
  'fetch',
  'browser',
])
const READ_TOOLS = new Set([
  'read',
  'grep',
  'glob',
  'find_file_by_name',
  'search',
  'notebook_read',
  'notebookread',
  'read_page_content',
  'read_subagent',
  'get_output',
  'list',
  'ls',
])
export const MAX_PROGRESS_LETTERS = 40

function toolLetter(name: string): string {
  const n = name.toLowerCase()
  if (n === 'think') return 'T'
  if (EDIT_TOOLS.has(n)) return 'E'
  if (WEB_TOOLS.has(n)) return 'W'
  if (READ_TOOLS.has(n)) return 'R'
  return 'C'
}

/** The work-line letter for one item — '' when the item contributes
 * none (system notes other than permission waits, breakers). */
function itemLetter(item: AgentItem): string {
  switch (item.t) {
    case 'thought':
      return 'T'
    case 'tool':
      return toolLetter(item.name)
    case 'system':
      return item.letter ?? ''
    default:
      return ''
  }
}

/** Detail-run membership: thoughts, tools and mid-turn system notes
 * collapse together; bubbles, merge offers and turn-terminal rows
 * break the run. */
function isDetail(item: AgentItem): boolean {
  return (
    item.t === 'thought' ||
    item.t === 'tool' ||
    (item.t === 'system' && !item.terminal)
  )
}

/** Fold consecutive work-detail runs into `group` items. A run only
 * becomes a group when it holds at least one thought or tool — bare
 * system notes pass through inline. The group key derives from the
 * first member's key so the live tail group keeps a stable identity
 * while it grows. */
export function collapseDetailRuns(items: AgentItem[]): AgentItem[] {
  const out: AgentItem[] = []
  let run: AgentItem[] = []
  const flush = () => {
    if (!run.some((i) => i.t === 'thought' || i.t === 'tool')) {
      out.push(...run)
    } else {
      const first = run[0]
      const raw = run.map(itemLetter).join('')
      out.push({
        t: 'group',
        key: `g${first.key}`,
        seq: first.seq,
        ts: first.ts,
        items: run,
        letters:
          raw.length > MAX_PROGRESS_LETTERS
            ? `${raw.slice(-MAX_PROGRESS_LETTERS)}…`
            : raw,
        pending: run.some((i) => i.t === 'tool' && i.pending),
      })
    }
    run = []
  }
  for (const item of items) {
    if (isDetail(item)) run.push(item)
    else {
      flush()
      out.push(item)
    }
  }
  flush()
  return out
}

/** Header state derived from frames — mirrors the journal-derived
 * vocabulary (running/idle/error/interrupted/waiting_permission). */
export function agentViewState(frames: AgentFrame[]): {
  state: string
  pendingPermission: boolean
} {
  let state = 'unknown'
  const pending = new Set<string>()
  for (const f of frames) {
    const d = f.data ?? {}
    if (f.kind === 'permission_request') {
      const rid = d.request_id
      if (rid != null) pending.add(String(rid))
    } else if (f.kind === 'permission_resolved') {
      const rid = d.request_id
      if (rid != null) pending.delete(String(rid))
    } else if (f.kind === 'turn_result') {
      state = 'idle'
    } else if (f.kind === 'error') {
      state = 'error'
    } else if (f.kind === 'interrupted') {
      state = 'interrupted'
    } else if (
      f.kind === 'user_message' ||
      f.kind === 'message' ||
      f.kind === 'thought' ||
      f.kind === 'tool_call' ||
      f.kind === 'tool_result'
    ) {
      state = 'running'
    }
  }
  return {
    state: pending.size ? 'waiting_permission' : state,
    pendingPermission: pending.size > 0,
  }
}

/** Tailwind classes for a journal-derived state dot — shared by the
 * agent chat header and the secretary stage's detailed-mode header. */
export function agentStateDotClass(state: string): string {
  switch (state) {
    case 'running':
      return 'bg-amber-400 animate-pulse'
    case 'waiting_permission':
      return 'bg-sky-400 animate-pulse'
    case 'idle':
      return 'bg-emerald-400'
    case 'error':
      return 'bg-red-500'
    default:
      return 'bg-zinc-600'
  }
}

/** Most recent turn_result token usage (normalized or raw). */
export function agentLastUsage(
  frames: AgentFrame[]
): { total?: unknown } | null {
  for (let i = frames.length - 1; i >= 0; i--) {
    const f = frames[i]
    if (f.kind !== 'turn_result') continue
    const u = (f.data?.usage_norm ?? f.data?.usage) as
      | Record<string, unknown>
      | undefined
    if (u && typeof u === 'object') {
      const total = u.total_tokens ?? u.totalTokens
      return total != null ? { total } : null
    }
    return null
  }
  return null
}
