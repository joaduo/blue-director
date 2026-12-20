import type {
  BusEvent,
  ConvEntry,
  ConversationChoice,
  SecretaryModels,
} from '../../types'

import { AGENT, del, get, post } from './http'

// Bus-event → store contract: docs/reference/event-bus.md — the
// identity types below mirror the session fields the bus streams.

/** Store-era conflict reported in the bus snapshot — the store was
 * stamped by a different backend family and must be fixed manually. */
export interface ModeConflict {
  stored: string
  configured: string
  store_dir: string
}

/** Identity of the server-current conversation — `GET /session` and
 * the session fields of `hello_ack` / `conversation_changed`
 * (docs/reference/event-bus.md). */
export interface SessionIdentity {
  ref?: string | null
  title?: string | null
  day?: string
  backend?: string | null
  blue_id?: string | null
  /** The conversation's own agent + model (model null = default). */
  agent?: string | null
  model?: string | null
  /** What a new conversation gets (`agent.secretary.agent`/`model`). */
  default_agent?: string | null
  default_model?: string | null
  /** Project/tag filing of the conversation. */
  projects?: string[]
  tags?: string[]
  server_time?: number
  /** Epoch that bumps on every server-side new/resume — orders
   * snapshots and detects missed switches. */
  conversation_version?: number
  mode_conflict?: ModeConflict
}

/** Binding of ANY conversation — `GET /conversations/{ref}/identity`.
 * `conversation_version` here is still the SERVER-CURRENT epoch, never
 * a staleness signal for a pinned focus. */
export interface ConversationIdentity extends SessionIdentity {
  ref: string
  /** Is it the server-current conversation. */
  active?: boolean
}

/** Lightweight revalidation: which conversation is current on the
 * server, for a client that suspects a missed switch. */
export const session = () => get<SessionIdentity>(AGENT, '/session')

/** Stored events of a conversation in a range (docs/reference/event-bus.md):
 * `after` → oldest first from there; `before` or neither → the
 * newest `limit` below it. `ref` may be `current`. */
export const events = (
  ref: string,
  opts: { after?: number; before?: number; limit?: number; kinds?: string[] } = {}
) => {
  const p = new URLSearchParams()
  if (opts.after != null) p.set('after', String(opts.after))
  if (opts.before != null) p.set('before', String(opts.before))
  if (opts.limit != null) p.set('limit', String(opts.limit))
  if (opts.kinds?.length) p.set('kinds', opts.kinds.join(','))
  return get<{ ref: string; events: BusEvent[]; has_more: boolean }>(
    AGENT,
    `/conversations/${encodeURIComponent(ref)}/events?${p}`
  )
}

export const conversations = (
  recent = false,
  archived?: 'only' | 'all',
  filters?: { project?: string; tag?: string }
) => {
  const p = new URLSearchParams()
  if (recent) p.set('recent', '1')
  if (archived) p.set('archived', archived)
  if (filters?.project) p.set('project', filters.project)
  if (filters?.tag) p.set('tag', filters.tag)
  const qs = p.toString()
  return get<{
    day?: string
    days?: string[]
    current_ref?: string | null
    conversations: ConvEntry[]
  }>(AGENT, `/conversations${qs ? `?${qs}` : ''}`)
}

/** `choice` picks the agent + model serving the conversation
 * (default: the configured secretary agent/model).
 * `activate: false` creates without switching the server-current
 * conversation (a decoupled client) — no `conversation_changed`.
 * `projects` files it under project names from the start —
 * registry-validated server-side ("new conversation here"). */
export const newConversation = (
  title?: string,
  choice?: ConversationChoice,
  activate = true,
  projects?: string[]
) =>
  post<{ ref: string; title: string } & ConversationChoice>(
    AGENT,
    '/conversations/new',
    {
      title,
      agent: choice?.agent ?? undefined,
      model: choice?.model ?? undefined,
      ...(activate ? {} : { activate: false }),
      ...(projects?.length ? { projects } : {}),
    }
  )

/** File a conversation under project names + free-form tags — only
 * the provided fields change; `[]` clears one. */
export const organizeConversation = (
  ref: string,
  fields: { projects?: string[]; tags?: string[] }
) =>
  post<{ ref: string; projects: string[]; tags: string[] }>(
    AGENT,
    '/conversations/organize',
    { ref, ...fields }
  )

/** Binding of one conversation without switching to it. */
export const conversationIdentity = (ref: string) =>
  get<ConversationIdentity>(
    AGENT,
    `/conversations/${encodeURIComponent(ref)}/identity`
  )

/** Re-pick the agent/model of a conversation whose agent session
 * doesn't exist yet (400 `session_bound` once it does). */
export const setConversationAgent = (
  ref: string | null,
  choice: ConversationChoice
) =>
  post<{ ref: string } & ConversationChoice>(AGENT, '/conversations/agent', {
    ref: ref ?? undefined,
    agent: choice.agent ?? undefined,
    model: choice.model ?? undefined,
  })

/** Models one secretary agent offers + choosable agents/defaults
 * (new-conversation picker). */
export const secretaryModels = (agentName?: string) =>
  get<SecretaryModels>(
    AGENT,
    `/secretary/models${agentName ? `?agent=${encodeURIComponent(agentName)}` : ''}`
  )

export const resume = (ref: string) =>
  post<{ ref: string; title: string }>(AGENT, '/conversations/resume', {
    ref,
  })

export const rename = (ref: string, title: string) =>
  post<{ ref: string; title: string }>(AGENT, '/conversations/rename', {
    ref,
    title,
  })

/** Hide/show a conversation in listings — visual only, stays
 * resumable (`POST /conversations/archive`). */
export const archiveConversation = (ref: string, archived: boolean) =>
  post<{ ref: string; archived: boolean }>(
    AGENT,
    '/conversations/archive',
    { ref, archived }
  )

/** Quotable message of a conversation (`GET .../fork/messages`) —
 * `event_id` is the stored journal event its bubble anchors to
 * (null: the pairing drifted, that row can't anchor a fork). */
export interface ForkMessage {
  i: number
  role: 'user' | 'agent'
  event_id: number | null
  ts?: string | null
  preview: string
}

/** The fork picker's range list — user/agent messages + bubble
 * anchor ids. */
export const forkMessages = (ref: string) =>
  get<{ ref: string; messages: ForkMessage[] }>(
    AGENT,
    `/conversations/${encodeURIComponent(ref)}/fork/messages`
  )

/** Create a NEW conversation seeded from a slice of `ref`
 * (`POST .../fork`): `quote` copies `before`/`after` messages around
 * the anchor onto a fresh agent session; `full` forks the bound
 * agent session at the anchor's step and carries records up to it —
 * the response's `fallback: "quote"` reports a degraded full fork.
 * `activate` (default) makes the new conversation server-current. */
export const forkConversation = (
  ref: string,
  req: {
    mode: 'quote' | 'full'
    anchor_event_id: number
    before?: number
    after?: number
    title?: string
    activate?: boolean
  }
) =>
  post<{
    ref: string
    title: string
    mode: 'quote' | 'full'
    messages?: number
    blue_id?: string
    fallback?: string
    fallback_reason?: string
  }>(AGENT, `/conversations/${encodeURIComponent(ref)}/fork`, req)

export const deleteConversation = (ref: string) =>
  del<{
    ref: string
    plans_removed?: number
    current?: { ref: string; title: string | null } | null
  }>(
    AGENT,
    `/conversations/${encodeURIComponent(ref)}`
  )

export const chatInterrupt = (conversation?: string | null) =>
  post<{ interrupted: boolean }>(
    AGENT,
    `/chat/interrupt${conversation ? `?conversation=${encodeURIComponent(conversation)}` : ''}`
  )

/** Opt-in deep search inside secretary message bodies — server
 * scans every stored conversation file. */
export const searchConversations = (q: string) =>
  get<{
    results: {
      ref: string
      title: string | null
      hits: { id: number; type: string; snippet: string }[]
    }[]
  }>(AGENT, `/search/conversations?q=${encodeURIComponent(q)}`)
