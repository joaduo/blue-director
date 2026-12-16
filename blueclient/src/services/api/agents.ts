import type {
  AgentBackendModels,
  AgentFrame,
  AgentSession,
  MergeOfferStatus,
} from '../../types'

import { AGENT, get, post } from './http'

// Bus-event → store contract: docs/reference/event-bus.md — session
// lifecycle events drive these listings' refreshes.

/** Enabled coding-agent backends + the runtime default (dispatch
 * backend picker). */
export const agentBackends = () =>
  get<{ enabled: string[]; default: string }>(AGENT, '/agents/backends')

/** Selectable models per enabled backend (dispatch + agent chat
 * model pickers); `agent` narrows to one backend. */
export const agentModels = (agentName?: string) =>
  get<{ models: Record<string, AgentBackendModels> }>(
    AGENT,
    `/agents/models${agentName ? `?agent=${encodeURIComponent(agentName)}` : ''}`
  )

/** Switch a session's model — hot on devin (`applied: "live"`), via
 * reconnect on claude (409 session_busy while a turn runs). */
export const agentSetModel = (ref: string, model: string) =>
  post<{ blue_id: string; model: string; applied: 'live' | 'reconnect' }>(
    AGENT,
    `/agents/sessions/${encodeURIComponent(ref)}/model`,
    { model }
  )

export const agentSessions = (project?: string) =>
  get<{ sessions: AgentSession[] }>(
    AGENT,
    `/agents/sessions${project ? `?project=${encodeURIComponent(project)}` : ''}`
  )

export const agentSession = (ref: string) =>
  get<AgentSession>(
    AGENT,
    `/agents/sessions/${encodeURIComponent(ref)}`
  )

export const agentMessage = (ref: string, text: string) =>
  post(AGENT, `/agents/sessions/${encodeURIComponent(ref)}/messages`, {
    text,
  })

export const agentInterrupt = (ref: string) =>
  post(AGENT, `/agents/sessions/${encodeURIComponent(ref)}/interrupt`)

/** Merge the session's checkout branch onto the principal repo's
 * default branch — the agent-finish 'merge to main'; project +
 * checkout name are resolved server-side. Successful finishes only. */
export const agentMergeSession = (ref: string) =>
  post<Record<string, unknown>>(
    AGENT,
    `/agents/sessions/${encodeURIComponent(ref)}/merge`
  )

/** Live status of a stored `merge_offer` — `{status, detail?}` —
 * derived on read, never stored. `offerId` is the offer event's id:
 * its timestamp supplies the age the expiry check needs. */
export const agentMergeStatus = (ref: string, offerId?: number) =>
  get<{ status: MergeOfferStatus; detail?: string | null }>(
    AGENT,
    `/agents/sessions/${encodeURIComponent(ref)}/merge-status` +
      (offerId ? `?offer_id=${offerId}` : '')
  )

/** Destructive purge via the existing `agent_delete` tool dispatch:
 * sidecar `DELETE ?purge=true` — journal, index entry and CLI-side
 * state. Tool errors ride a 200 body, so unwrap them. */
export const agentDelete = async (ref: string) => {
  const res = await post<Record<string, unknown> & { error?: string }>(
    AGENT,
    '/tools/agent_delete',
    { session_id: ref }
  )
  if (res.error) throw new Error(res.error)
  return res
}

export const agentEvents = (
  ref: string,
  opts: {
    since?: number
    limit?: number
    kinds?: string
    before_seq?: number
  } = {}
) => {
  const p = new URLSearchParams({ since: String(opts.since ?? 0) })
  if (opts.limit != null) p.set('limit', String(opts.limit))
  if (opts.kinds) p.set('kinds', opts.kinds)
  if (opts.before_seq != null) {
    p.set('before_seq', String(opts.before_seq))
  }
  return get<{ events: AgentFrame[] }>(
    AGENT,
    `/agents/sessions/${encodeURIComponent(ref)}/events?${p}`
  )
}

/** Kill reported leftover processes — the notifications drawer's
 * per-notification action. The sidecar re-verifies each pid's
 * start-time before signalling (PID-reuse guard); `project` routes
 * to the sidecar that owns the process namespace. */
export const killProcesses = (
  project: string | undefined,
  processes: { pid: number; start?: string; user?: string }[]
) =>
  post<{ results: { pid: number; status: string; detail?: string }[] }>(
    AGENT,
    '/agents/processes/kill',
    { project, processes }
  )

export const agentNotify = (ref: string, notify: boolean) =>
  post(AGENT, `/agents/sessions/${encodeURIComponent(ref)}/notify`, {
    notify,
  })

/** Opt-in deep search inside coding-agent session journals — one
 * events fetch per session on the sidecar. */
export const searchAgentSessions = (q: string) =>
  get<{
    results: {
      blue_id: string
      agent?: string | null
      project?: string | null
      name?: string | null
      title?: string | null
      plan_path?: string | null
      state?: string | null
      hits: { seq: number; kind: string; snippet: string }[]
    }[]
  }>(AGENT, `/search/agent-sessions?q=${encodeURIComponent(q)}`)
