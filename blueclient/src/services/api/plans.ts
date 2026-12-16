import type {
  PlanGroup,
  PlanQueueEntry,
  PlanQueueEntryDetail,
  PlanQueueLane,
} from '../../types'

import { AGENT, del, get, planPath, post } from './http'

// Bus-event → store contract: docs/reference/event-bus.md — plan and
// queue events drive these listings' refreshes.

export const plans = () => get<{ groups: PlanGroup[] }>(AGENT, '/plans')

export const planContent = (name: string) =>
  get<{ name: string; content: string }>(AGENT, `/plans/${planPath(name)}`)

/** Associate a plan draft with a project — the dispatch default +
 * the drawers' group/filter dimension; `null` clears it. */
export const setPlanProject = (plan_path: string, project: string | null) =>
  post<{ path: string; project: string | null }>(
    AGENT,
    '/plans/set-project',
    { plan_path, project }
  )

/** Destructive plan delete — the draft file goes and every agent
 * session bound to it is purged (the plan→agent cascade; a live
 * session refuses with 409 `plan_busy`). */
export const deletePlan = (name: string) =>
  del<{
    ok: boolean
    sessions_purged: string[]
    sessions_skipped: Record<string, string>
    queue_entries_dropped: number
  }>(
    AGENT,
    `/plans/${planPath(name)}`
  )

export const planQueues = () =>
  get<{ queues: PlanQueueLane[] }>(AGENT, '/plan-queues')

/** One queue entry + its plan file's content — the projects
 * drawer's plan detail column. */
export const planQueueEntry = (key: string, entry: string) =>
  get<PlanQueueEntryDetail>(
    AGENT,
    `/plan-queues/${encodeURIComponent(key)}/${encodeURIComponent(entry)}`
  )

/** Append a plan to a lane (`<project>:<checkout>` resolved
 * server-side); auto-dispatches when it lands on an idle head.
 * `dispatch_error` = the entry queued but its head dispatch
 * failed. */
export const planQueueEnqueue = (
  plan_path: string,
  project: string,
  opts?: {
    checkout?: string
    agent?: string
    model?: string
    drain?: string
  }
) =>
  post<{
    queued: boolean
    key: string
    position?: number
    entry?: PlanQueueEntry
    dispatched?: boolean
    drained?: number
    dispatch_error?: { error?: string; message?: string }
  }>(AGENT, '/plan-queues', { plan_path, project, ...opts })

export const planQueueRemove = (key: string, entry: string) =>
  del(
    AGENT,
    `/plan-queues/${encodeURIComponent(key)}/${encodeURIComponent(entry)}`
  )

export const planQueueReorder = (
  key: string,
  entry: string,
  position: number
) =>
  post(
    AGENT,
    `/plan-queues/${encodeURIComponent(key)}/reorder`,
    { entry, position }
  )

export const planQueueAdvance = (key: string) =>
  post(AGENT, `/plan-queues/${encodeURIComponent(key)}/advance`, {})

/** Prune a lane's `done` entries — the finished-chain record;
 * pending/dispatched/failed stay. */
export const planQueueDrain = (key: string) =>
  post<{ drained: number; key: string }>(
    AGENT,
    `/plan-queues/${encodeURIComponent(key)}/drain`,
    {}
  )

export const dispatch = (
  plan_path: string,
  project?: string,
  agent?: string,
  opts?: {
    branch_mode?: string
    branch_base?: string
    branch_name?: string
    branch_fetch?: string
    pre_setup?: string
    worktree?: string
    /** Omit for the backend's default model. */
    model?: string
  }
) =>
  post<{ dispatch_id: string; blue_id: string }>(AGENT, '/dispatch', {
    plan_path,
    project,
    agent,
    ...opts,
  })
