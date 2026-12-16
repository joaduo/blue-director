import { defineStore } from 'pinia'
import { computed, reactive, ref } from 'vue'
import { agent } from '../services/api'
import { planDisplayName, planOpKey } from './plans'
import { useUiStore } from './ui'
import type { PlanInfo, PlanQueueEntry, PlanQueueLane } from '../types'

const PHASE_DOT: Record<NonNullable<PlanQueueEntry['phase']>, string> = {
  running: 'animate-pulse bg-amber-400',
  awaiting_commit: 'bg-emerald-400',
  done: 'bg-emerald-400',
  failed: 'bg-red-500',
  pending: 'bg-zinc-400',
}

/** Status-dot classes for a queue entry — keyed on the server's
 * derived `phase`; older servers without it fall back to `status`. */
export function entryDot(e: PlanQueueEntry): string {
  if (e.phase && e.phase in PHASE_DOT) return PHASE_DOT[e.phase]
  if (e.status === 'dispatched') return PHASE_DOT.running
  return PHASE_DOT[e.status] ?? PHASE_DOT.pending
}

/** 1-based position among the lane's pending entries — 0 when the
 * entry isn't pending (or the lane is unknown). */
export function pendingPosition(
  lane: PlanQueueLane | undefined,
  e: PlanQueueEntry
): number {
  if (!lane || e.status !== 'pending') return 0
  return (
    lane.entries
      .filter((x) => x.status === 'pending')
      .findIndex((x) => x.id === e.id) + 1
  )
}

/** Tooltip for the queued badge on a pending entry — "Queued —
 * position N on project · checkout" when the lane is known. */
export function queuedTip(
  lane: PlanQueueLane | undefined | null,
  e: PlanQueueEntry
): string {
  const pos = pendingPosition(lane ?? undefined, e)
  const where = lane ? ` on ${lane.project} · ${lane.checkout}` : ''
  return pos > 0 ? `Queued — position ${pos}${where}` : `Queued${where}`
}

/** Slashes are the only difference a stored path can carry:
 * repeated/trailing slashes collapse, backslashes unify. */
function normalizePlanPath(p: string): string {
  return p.replace(/\\/g, '/').replace(/\/{2,}/g, '/').replace(/\/+$/, '')
}

/** A queue entry's `plan_path` names the same draft as
 * `PlanInfo.path`: exact equality, or an absolute stored path ending
 * in `/<planPath>` (the server resolves drafts to absolute paths
 * before enqueueing while `PlanInfo.path` stays base-relative).
 * Basenames never match alone — same-named drafts in different
 * conversation dirs must not collide. */
export function samePlanPath(storedPath: string, planPath: string): boolean {
  const stored = normalizePlanPath(storedPath)
  const rel = normalizePlanPath(planPath)
  if (!stored || !rel) return false
  return stored === rel || stored.endsWith(`/${rel}`)
}

/** The entry is mergeable — its session can answer
 * `POST /agents/sessions/{ref}/merge`: a run past `pending` with a
 * blue_id whose commits are not on main yet. Running sessions stay
 * mergeable on gitserver-backed projects — the merge reads the
 * store's last-published ref, never the busy worktree; `failed`
 * entries are refused `not_successful`, so they never carry the
 * button. */
export function mergeableEntry(e: PlanQueueEntry): boolean {
  return (
    !!e.blue_id &&
    !e.merged &&
    e.status !== 'pending' &&
    e.status !== 'failed' &&
    e.phase !== 'failed'
  )
}

/** Op-result keys for queue rows (`ui.op`): a lane header for
 * advance/drain, a single entry for remove/move/merge. */
export function laneOpKey(key: string): string {
  return `lane:${key}`
}
export function queueOpKey(id: string): string {
  return `queue:${id}`
}

/** Plan dispatch queues — serial chained plans per
 * (project, checkout), shown in the plans drawer's Queues tab. */
export const usePlanQueuesStore = defineStore('planQueues', () => {
  const lanes = ref<PlanQueueLane[]>([])
  /** Entry ids armed for a second-click remove. */
  const confirming = ref<string | null>(null)
  /** Entry ids armed for a second-click merge. */
  const confirmingMerge = ref<string | null>(null)
  /** Lane keys armed for a second-click drain. */
  const confirmingDrain = ref<string | null>(null)
  /** blue_ids merged from plan surfaces — hides the plan-row button
   * until the queue re-probe flags the session's entry `merged`
   * (same role as the agents drawer's local `mergedIds`). */
  const mergedSessions = reactive(new Set<string>())
  const busy = ref(false)
  /** Entries removed locally — the row is held in its lane for a beat
   * so the green result stays readable, then the next refresh drops
   * it for real (the deferred row exit). */
  const leaving = new Map<
    string,
    { laneKey: string; entry: PlanQueueEntry; index: number }
  >()
  const ui = useUiStore()

  async function refresh() {
    try {
      const next = (await agent.planQueues()).queues
      if (leaving.size) {
        for (const [id, held] of leaving) {
          const lane = next.find((l) => l.key === held.laneKey)
          if (lane && !lane.entries.some((e) => e.id === id)) {
            lane.entries.splice(
              Math.min(held.index, lane.entries.length),
              0,
              held.entry
            )
          }
        }
      }
      lanes.value = next
    } catch {
      // Older server without the endpoint — the tab shows empty.
      lanes.value = []
    }
  }

  /** Lanes whose head is a live dispatch — the running workers a new
   * plan can queue behind (`running` or `awaiting_commit`; a
   * `dispatched` entry without `phase` reads running on older
   * servers). */
  const runningLanes = computed(() =>
    lanes.value.filter((l) =>
      l.entries.some(
        (e) =>
          e.status === 'dispatched' &&
          (!e.phase || e.phase === 'running' || e.phase === 'awaiting_commit')
      )
    )
  )

  /** Post-enqueue reporting shared by both enqueue paths: the queue
   * accepted the plan, but its immediate dispatch may have failed —
   * that lands as an error on top of the queued result. */
  function noteEnqueueResult(planPath: string, res: {
    key?: string
    dispatched?: boolean
    dispatch_error?: { message?: string; error?: string } | null
  }) {
    if (!res.dispatch_error) return
    const d = res.dispatch_error
    const msg = `queued but its dispatch failed — ${
      d.message || d.error || 'unknown'
    }`
    ui.toast(msg, 'error')
    ui.setOp(planOpKey(planPath), 'error', `${planDisplayName(planPath)}: ${msg}`)
  }

  /** Append a plan to a lane — chains behind its live head by
   * default. */
  async function enqueue(
    planPath: string,
    lane: PlanQueueLane,
    opts?: { agent?: string | null; model?: string | null }
  ) {
    busy.value = true
    try {
      const res = await ui.track(
        agent.planQueueEnqueue(planPath, lane.project, {
          checkout: lane.checkout,
          agent: opts?.agent ?? undefined,
          model: opts?.model ?? undefined,
        }),
        {
          pending: `Enqueueing ${planDisplayName(planPath)}…`,
          ok: (r) =>
            r.dispatched
              ? `${planDisplayName(planPath)}: dispatched on ${r.key}`
              : `${planDisplayName(planPath)}: queued on ${r.key}`,
          title: `Enqueue ${planDisplayName(planPath)}`,
          key: planOpKey(planPath),
          refs: { project: lane.project, plan_path: planPath },
        }
      )
      if (res === undefined) return undefined
      noteEnqueueResult(planPath, res)
      await refresh()
      return res
    } finally {
      busy.value = false
    }
  }

  /** Enqueue onto a project's lane from a plan's association alone —
   * no checkout pick; the server lands it on `<project>:main` (or the
   * running lane's head, chaining as usual). */
  async function enqueueOnProject(
    planPath: string,
    project: string,
    opts?: { agent?: string | null; model?: string | null }
  ) {
    busy.value = true
    try {
      const res = await ui.track(
        agent.planQueueEnqueue(planPath, project, {
          agent: opts?.agent ?? undefined,
          model: opts?.model ?? undefined,
        }),
        {
          pending: `Enqueueing ${planDisplayName(planPath)}…`,
          ok: (r) =>
            r.dispatched
              ? `${planDisplayName(planPath)}: dispatched on ${r.key}`
              : `${planDisplayName(planPath)}: queued on ${r.key}`,
          title: `Enqueue ${planDisplayName(planPath)}`,
          key: planOpKey(planPath),
          refs: { project, plan_path: planPath },
        }
      )
      if (res === undefined) return undefined
      noteEnqueueResult(planPath, res)
      await refresh()
      return res
    } finally {
      busy.value = false
    }
  }

  /** Two-step remove: first call arms, second executes. The row is
   * held briefly so the green result is readable before it exits. */
  async function remove(entry: PlanQueueEntry) {
    if (confirming.value !== entry.id) {
      confirming.value = entry.id
      return false
    }
    confirming.value = null
    busy.value = true
    const name = planDisplayName(entry.plan_path)
    try {
      const res = await ui.track(
        agent.planQueueRemove(`${entry.project}:${entry.checkout}`, entry.id),
        {
          pending: `Removing ${name}…`,
          ok: `Removed ${name}`,
          title: `Remove ${name} from queue`,
          key: queueOpKey(entry.id),
          refs: { project: entry.project, plan_path: entry.plan_path },
        }
      )
      if (res === undefined) return false
      const lane = lanes.value.find(
        (l) => l.key === `${entry.project}:${entry.checkout}`
      )
      leaving.set(entry.id, {
        laneKey: `${entry.project}:${entry.checkout}`,
        entry,
        index: lane ? lane.entries.indexOf(entry) : 0,
      })
      setTimeout(() => {
        leaving.delete(entry.id)
        void refresh()
      }, 800)
      await refresh()
      return true
    } finally {
      busy.value = false
    }
  }

  /** Move a pending entry one step within its lane. */
  async function move(
    lane: PlanQueueLane,
    entry: PlanQueueEntry,
    delta: number
  ) {
    const pending = lane.entries.filter((e) => e.status === 'pending')
    const i = pending.findIndex((e) => e.id === entry.id)
    const target = i + delta
    if (i < 0 || target < 0 || target >= pending.length) return
    busy.value = true
    try {
      const res = await ui.track(
        agent.planQueueReorder(lane.key, entry.id, target + 1),
        {
          pending: `Reordering ${planDisplayName(entry.plan_path)}…`,
          ok: `Moved ${planDisplayName(entry.plan_path)} to position ${
            target + 1
          }`,
          title: `Reorder ${planDisplayName(entry.plan_path)}`,
          key: queueOpKey(entry.id),
          refs: { project: entry.project, plan_path: entry.plan_path },
        }
      )
      if (res === undefined) return
      await refresh()
    } finally {
      busy.value = false
    }
  }

  /** The queue entry a session ran under — matched by blue_id, else
   * its dispatch_id. Its `merged` flag is the re-probed truth behind
   * every merge affordance (agent chat card, agents drawer row). */
  function entryForSession(blueId: string, dispatchId?: string | null) {
    for (const lane of lanes.value) {
      for (const e of lane.entries) {
        if (
          e.blue_id === blueId ||
          (dispatchId && e.dispatch_id === dispatchId)
        ) {
          return e
        }
      }
    }
    return null
  }

  /** The queue entry tracking a plan draft — matched by path (the
   * store keeps absolute `plan_path`s while `PlanInfo.path` is
   * base-relative), preferring the draft's associated project, then
   * the newest `enqueued_at` with lane order as the tie-breaker. The
   * lane comes back too so callers can compute queue position. */
  function entryForPlan(
    plan: PlanInfo
  ): { entry: PlanQueueEntry; lane: PlanQueueLane } | null {
    let best: { entry: PlanQueueEntry; lane: PlanQueueLane } | null = null
    let bestOnProject = false
    for (const lane of lanes.value) {
      for (const entry of lane.entries) {
        if (!samePlanPath(entry.plan_path, plan.path)) continue
        const onProject = !!plan.project && entry.project === plan.project
        if (
          !best ||
          (onProject && !bestOnProject) ||
          (onProject === bestOnProject &&
            (entry.enqueued_at ?? '') > (best.entry.enqueued_at ?? ''))
        ) {
          best = { entry, lane }
          bestOnProject = onProject
        }
      }
    }
    return best
  }

  /** Two-step merge: first call arms, second merges the session's
   * published branch onto the repo's default branch — the
   * gitserver-side merge (no worktree touch), so a still-running
   * worker merges whatever head was last pushed. */
  async function merge(entry: PlanQueueEntry) {
    if (!entry.blue_id) return false
    if (confirmingMerge.value !== entry.id) {
      confirmingMerge.value = entry.id
      return false
    }
    confirmingMerge.value = null
    busy.value = true
    const name = planDisplayName(entry.plan_path)
    try {
      const res = await ui.track(
        agent.agentMergeSession(entry.blue_id),
        {
          pending: `Merging ${name} to main…`,
          ok: `${name}: merged to the main repo`,
          title: `Merge ${name}`,
          key: queueOpKey(entry.id),
          refs: {
            project: entry.project,
            blueId: entry.blue_id,
            plan_path: entry.plan_path,
          },
        }
      )
      if (res === undefined) return false
      await refresh()
      return true
    } finally {
      busy.value = false
    }
  }

  /** The plan's dispatch is mergeable — a successful finish (`done` +
   * `idle`) with a blue_id whose work is not on main yet. Plans the
   * queue doesn't know stay mergeable — the endpoint refuses with the
   * reason, same contract as the agents drawer row. */
  function mergeablePlan(p: PlanInfo | null | undefined): boolean {
    const d = p?.dispatch
    return (
      !!d?.blue_id &&
      d.done &&
      d.state === 'idle' &&
      !mergedSessions.has(d.blue_id) &&
      entryForSession(d.blue_id, d.id)?.merged !== true
    )
  }

  /** Two-step merge for a plan draft's finished dispatch — shares the
   * `confirmingMerge` armed slot keyed on the plan path, so arming a
   * plan disarms an armed queue entry and vice versa. */
  async function mergePlan(p: PlanInfo) {
    const d = p.dispatch
    if (!d?.blue_id) return false
    if (confirmingMerge.value !== p.path) {
      confirmingMerge.value = p.path
      return false
    }
    confirmingMerge.value = null
    busy.value = true
    const name = planDisplayName(p.path)
    try {
      const res = await ui.track(agent.agentMergeSession(d.blue_id), {
        pending: `Merging ${name} to main…`,
        ok: `${name}: merged to the main repo`,
        title: `Merge ${name}`,
        key: planOpKey(p.path),
        refs: { project: p.project, blueId: d.blue_id, plan_path: p.path },
      })
      if (res === undefined) return false
      mergedSessions.add(d.blue_id)
      await refresh()
      return true
    } finally {
      busy.value = false
    }
  }

  /** Commit the finished head and dispatch the next queued plan. */
  async function advance(lane: PlanQueueLane) {
    busy.value = true
    try {
      const res = await ui.track(agent.planQueueAdvance(lane.key), {
        pending: `Advancing ${lane.key}…`,
        ok: `Advanced ${lane.key}`,
        title: `Advance ${lane.key}`,
        key: laneOpKey(lane.key),
        refs: { project: lane.project },
      })
      if (res === undefined) return false
      await refresh()
      return true
    } finally {
      busy.value = false
    }
  }

  /** Two-step drain: first call arms, second prunes the lane's done
   * entries — the finished-chain record; pending/dispatched/failed
   * stay. */
  async function drain(lane: PlanQueueLane) {
    if (confirmingDrain.value !== lane.key) {
      confirmingDrain.value = lane.key
      return false
    }
    confirmingDrain.value = null
    busy.value = true
    try {
      const res = await ui.track(agent.planQueueDrain(lane.key), {
        pending: `Draining ${lane.key}…`,
        ok: (r) =>
          `Drained ${r.drained} finished entr${
            r.drained === 1 ? 'y' : 'ies'
          } from ${lane.key}`,
        title: `Drain ${lane.key}`,
        key: laneOpKey(lane.key),
        refs: { project: lane.project },
      })
      if (res === undefined) return false
      await refresh()
      return true
    } finally {
      busy.value = false
    }
  }

  // Fetch once on first use — `plan_queue_changed` bus events keep
  // the lanes current from there, so plan rows mounted before any
  // queue surface opened still see their pending entries.
  void refresh()

  return {
    lanes,
    runningLanes,
    confirming,
    confirmingMerge,
    confirmingDrain,
    busy,
    refresh,
    entryForSession,
    entryForPlan,
    enqueue,
    enqueueOnProject,
    remove,
    move,
    merge,
    mergeablePlan,
    mergePlan,
    advance,
    drain,
  }
})
