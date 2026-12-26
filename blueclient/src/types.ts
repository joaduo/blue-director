/** Server-derived status of a stored `merge_offer` (the
 * `GET …/merge-status` payload); `unknown` covers older servers. */
export type MergeOfferStatus =
  | 'pending'
  | 'merged'
  | 'gone'
  | 'error'
  | 'expired'
  | 'unknown'

/** One stored `merge_offer` record's bubble payload — a successful
 * agent finish's inline merge-to-main offer. `offerId` is the offer
 * event's id (it encodes the UTC-ms timestamp = the offer's age). */
export interface MergeOffer {
  blueId: string
  dispatchId?: string | null
  agent?: string | null
  project?: string | null
  checkout?: string | null
  checkoutName?: string | null
  offerId: number
  status: MergeOfferStatus
  detail?: string | null
}

/** A stored `merge_offer` queued for the journal view — `ts` is the
 * offer event's time in seconds (same unit as `AgentFrame.ts`) so it
 * can be interleaved with journal items at the position it landed. */
export interface MergeOfferEntry {
  key: string
  ts: number
  offer: MergeOffer
}

/** A structured file reference attached to a prompt — the composer's
 * mention chips. `kind: 'file'` is a checkout-relative path under
 * `project`; `kind: 'plan'` is a plans_dir-relative draft of the
 * `#plans` pseudo-project. The server expands them into the turn's
 * `[System note: file mentions]` prompt add-on (the stored user text
 * stays clean) and echoes them on `user_message`/`turn_queued`. */
export interface FileMention {
  kind: 'file' | 'plan'
  project: string
  path: string
  /** 1-based inclusive line range — absent = whole file. */
  line_start?: number
  line_end?: number
  /** Custom chip text — absent = the compressed default
   * (`<project> <parent> <basename>` — see `mentionLabel`). */
  label?: string
}

/** Last links of a mention path — `a/b/c.py` → `b c.py`, a trailing
 * `/` keeps it (directories). Mirrors `_compact_path` in
 * `bluedirector/mentions.py`. */
function compactMentionPath(path: string): string {
  if (path.endsWith('/')) {
    const t = path.replace(/\/+$/, '')
    return t.slice(t.lastIndexOf('/') + 1) + '/'
  }
  return path.split('/').slice(-2).join(' ')
}

/** Chip text of a mention — mirrors `bluedirector/mentions.py`
 * `mention_label`: `<project> <parent> <basename>` compressed (dirs
 * keep the trailing `/`, plans keep the `#plans` sigil), plus any
 * `:a-b` line range. `m.label` wins when set. */
export function mentionLabel(m: FileMention): string {
  if (m.label) return m.label
  const project = m.project || (m.kind === 'plan' ? '#plans' : '')
  const tail = compactMentionPath(m.path)
  let label = project ? `${project} ${tail}` : tail
  if (m.line_start != null) {
    label +=
      m.line_end != null && m.line_end !== m.line_start
        ? `:${m.line_start}-${m.line_end}`
        : `:${m.line_start}`
  }
  return label
}

/** `@`-sigiled chip text — the label form the prompt block's head
 * carries and journal bubbles re-parse. */
export const mentionAtLabel = (m: FileMention) => `@${mentionLabel(m)}`

export interface ChatMsg {
  id: number
  role: 'user' | 'agent' | 'system' | 'tool' | 'merge'
  source?: string
  text: string
  ts: string
  streaming?: boolean
  error?: boolean
  /** The turn ended on a user interrupt — the text is the partial
   * reply (or the "(interrupted)" marker). */
  interrupted?: boolean
  /** Text-only agent message (`quiet: true` — the agent's `__QUIET__` /
   * `__WAIT_ON__` directives): rendered, never spoken. */
  quiet?: boolean
  /** Ephemeral centered notice — removed when the next message is sent. */
  transient?: boolean
  /** Tool-call rows (role 'tool'): name/args from the call, response
   * filled by the result (or the journaled record on load). */
  name?: string
  args?: unknown
  response?: unknown
  pending?: boolean
  /** Correlates a tool_call with its tool_result across bus events. */
  callId?: string
  /** A prompt waiting in its conversation's queue (a turn is running
   * there) — it is sent when that turn finishes. */
  queued?: boolean
  /** The turn this bubble belongs to (own sends, queued prompts). */
  turnId?: string
  /** The reply's server-detected language (ISO 639-1, `und` dropped)
   * — stamped on `agent_message`/`message_end` events; picks the TTS
   * voice on speak/repeat. */
  lang?: string
  /** Stored `merge_offer` records (role 'merge') — the inline
   * merge-to-main bubble; status resolves in the background. */
  mergeOffer?: MergeOffer
  /** Structured file mentions of a `user_message` — echoed by the
   * server so the bubble can render the chips. */
  mentions?: FileMention[]
}

/** A prompt waiting in a conversation's server-side queue
 * (`turn_queued`, hello_ack `queued`). */
export interface QueuedPrompt {
  turn_id: string
  text: string
  source?: string
  source_kind?: string
  queued_at?: number
  /** Structured file mentions riding the prompt — chip labels on the
   * queued row. */
  mentions?: FileMention[]
}

export interface ConvEntry {
  ref: string
  title: string | null
  title_source?: string
  msg_count: number
  created_at?: string
  last_ts?: string
  last_used_at?: string
  /** Hidden from the default listings — visual only, stays resumable. */
  archived?: boolean
  active?: boolean
  /** Bound secagent session when the conversation is agent-backed. */
  blue_id?: string | null
  /** Agent + model serving the conversation (`model` null = the
   * agent's default); absent on the testing backends. */
  agent?: string | null
  model?: string | null
  /** A turn is running there right now (maybe in the background). */
  busy?: boolean
  /** Prompts waiting in its queue. */
  queued?: number
  /** Project names it's filed under — drawer grouping/filtering only. */
  projects?: string[]
  /** Free-form tags (no registry — anything goes). */
  tags?: string[]
}

export interface AgentSession {
  dispatch_id: string | null
  blue_id: string
  agent: string
  project: string
  name?: string | null
  title?: string | null
  plan_path?: string | null
  state: string
  pending_permission: boolean
  usage?: {
    total_tokens?: number | null
    cost_usd?: number | null
  } | null
  last_activity?: number | null
  done: boolean
  created_at?: number | null
  /** Secretary conversation that dispatched the plan (derived from
   * the plan dir), null when unknown. */
  conversation?: { ref: string; title: string | null } | null
  /** Effective model of the session; null when the backend doesn't
   * report one (older servers omit the field). */
  model?: string | null
  /** Per-session flag: turn-end notes reach the secretary as an
   * automated turn (default true; absent on older servers). */
  notify?: boolean
  /** The checkout dir the session ran in — a path, not the checkout
   * name; absent on older sidecars. */
  checkout?: string | null
  /** The checkout's name (`main` | `<project>-N`) — detail payload
   * only (`GET /agents/sessions/{ref}`); the session merge endpoint
   * resolves it again server-side. */
  checkout_name?: string | null
}

/** One selectable model of a coding-agent backend. */
export interface AgentModelOption {
  value: string
  name: string
}

/** The secretary's own agent catalog — `GET /secretary/models`: the
 * models of one agent plus the choosable agents and the configured
 * new-conversation defaults. */
export interface SecretaryModels {
  agent: string
  agents: string[]
  models: AgentModelOption[]
  /** The agent's own default model value, when known. */
  default: string | null
  default_agent: string | null
  default_model: string | null
}

/** Agent + model picked for a new / still-unbound conversation. */
export interface ConversationChoice {
  agent?: string | null
  model?: string | null
}

/** Per-backend model catalog — `GET /agents/models`. */
export interface AgentBackendModels {
  models: AgentModelOption[]
  /** Backend default model value, when known. */
  default: string | null
  /** true: switches hot on a live session (devin); false: applied by
   * reconnecting the session (claude). */
  live_switch: boolean
  /** Set when the list couldn't be fetched (`models` is then empty). */
  error?: string
}

export interface ProjectInfo {
  name: string
  path: string
  agent_user?: string
}

export interface PlanInfo {
  /** Path relative to the repo root (dispatch target). */
  path: string
  /** Path relative to plans_dir — may include a subdir. */
  name: string
  modified: string
  /** The draft's associated project — the dispatch default and the
   * drawers' group/filter dimension; null when unset. */
  project?: string | null
  dispatch: {
    id: string
    done: boolean
    state: string
    agent: string
    blue_id: string
    checkout?: string | null
  } | null
}

export interface PlanGroup {
  key: string
  label: string
  ref: string | null
  current: boolean
  plans: PlanInfo[]
}

/** One queued plan dispatch — pending, dispatched, done or failed. */
export interface PlanQueueEntry {
  id: string
  plan_path: string
  project: string
  checkout: string
  status: 'pending' | 'dispatched' | 'done' | 'failed'
  enqueued_at?: string
  agent?: string | null
  branch_mode?: string | null
  /** Requested base (as enqueued) — the dispatch's actual base is
   * `effective_branch_base`. */
  branch_base?: string | null
  /** Base the dispatch actually used (chain link / merged-tip re-base
   * / requested base). */
  effective_branch_base?: string | null
  /** Previous entry's branch this one was chained onto. */
  chained_from?: string | null
  branch_name?: string | null
  dispatch_id?: string | null
  blue_id?: string | null
  resolved_checkout?: string | null
  branch?: string | null
  result?: string | null
  /** Server-derived lifecycle phase (status + result): `running`,
   * `awaiting_commit` (turn ended, not yet advanced), `done`,
   * `failed`, `pending`. Absent on older servers. */
  phase?: 'pending' | 'running' | 'awaiting_commit' | 'done' | 'failed'
  /** Computed per call: the entry's committed head is already an
   * ancestor of the repo's main line. */
  merged?: boolean
}

/** A serial plan queue on one (project, checkout) pair. */
export interface PlanQueueLane {
  key: string
  project: string
  checkout: string
  pending: number
  entries: PlanQueueEntry[]
}

/** The last agent dispatched on a checkout plus the state it left —
 * server-side, persisted; gates the checkout's merge/sync actions. */
export interface CheckoutClaim {
  project: string
  checkout: string
  path?: string | null
  blue_id?: string | null
  dispatch_id?: string | null
  agent?: string | null
  plan_path?: string | null
  dispatched_at?: string | null
  finished_at?: string | null
  exit_kind?: string | null
  branch?: string | null
  head?: string | null
}

/** One session observed on a checkout (projects overview). */
export interface CheckoutSessionRef {
  blue_id: string
  agent?: string | null
  state: string
  name?: string | null
  plan_path?: string | null
}

/** One checkout (main repo or a `<project>-N` worktree) with its
 * live git state, queue, sessions and claim — from
 * `GET /projects/overview` (or progressively via
 * `/projects/overview/stream`), probed per call. */
export interface ProjectCheckout {
  name: string
  path: string
  worktree: boolean
  provisioned: boolean
  branch?: string | null
  head?: string | null
  dirty?: boolean
  files?: number
  bytes?: number
  busy: boolean
  sessions: CheckoutSessionRef[]
  queue?: PlanQueueLane | null
  claim?: CheckoutClaim | null
  actions: { enabled: boolean; reason?: string | null }
  /** `false` on a skeleton row of the progressive stream — live
   * fields (branch/head/dirty/busy/sessions/actions) not probed yet.
   * Absent on payloads from older servers (= probed). */
  probed?: boolean
  probe_error?: string
}

/** A registered project plus its checkouts (projects drawer). */
export interface ProjectOverview {
  name: string
  path: string
  agent_user?: string
  project?: string
  repo?: string | null
  /** Principal repo's default branch — the merge target; null when
   * the server could not resolve it. */
  default_branch?: string | null
  checkouts: ProjectCheckout[]
  /** `false` until the project's detail probe lands (progressive
   * `GET /projects/overview/stream`). */
  probed?: boolean
  /** The detail probe failed — the entry stays the skeleton. */
  probe_error?: string
}

/** A queue entry plus its plan file's content — the drawer's plan
 * detail column (`GET /plan-queues/{key}/{entry}`). */
export interface PlanQueueEntryDetail {
  key: string
  entry: PlanQueueEntry
  plan?: { path: string; content?: string | null } | null
}

/** A secretary bus event (docs/reference/event-bus.md). `id` is
 * `utc_ms × 1000 + n`: ordering, dedup and REST ranges in one field. */
export interface BusEvent {
  id: number
  type: string
  ref?: string
  turn_id?: string
  source?: string
  source_kind?: 'user' | 'automation'
  [k: string]: unknown
}

/** One persisted journal frame from a coding-agent session. */
export interface AgentFrame {
  seq: number
  ts: number
  kind: string
  data: Record<string, unknown>
  /** The emitting client's source label — stamped client-side from
   * the `journal` bus event the frame rode in on. */
  source?: string
  /** The bus event id the frame arrived on — stamped client-side.
   * `seq` restarts per agent session, so keys built on it collide
   * when a conversation spans a rebind/fork; the bus id is unique. */
  eventId?: number
}

export interface ActivityItem {
  id: number
  ts: string
  text: string
  kind: string
}
