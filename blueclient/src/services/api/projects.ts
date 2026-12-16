import type { ProjectInfo, ProjectOverview } from '../../types'

import { AGENT, get, post, sse } from './http'

// Bus-event → store contract: docs/reference/event-bus.md — claims,
// queue and agent-lifecycle events re-probe these listings.

export const projects = () =>
  get<{ projects: ProjectInfo[] }>(AGENT, '/projects')

/** Live checkouts + queues + claims per project — the projects
 * drawer; probed per call, never cached. */
export const projectsOverview = () =>
  get<{ projects: ProjectOverview[] }>(AGENT, '/projects/overview')

/** Progressive overview (SSE): `skeleton` → `{projects}` at once
 * (checkout shells, queues, claims; `probed: false`), `project` →
 * `{project}` per project as its probe lands, `done` → `{}`. */
export const projectsOverviewStream = (
  onEvent: (event: string, data: unknown) => void,
  signal?: AbortSignal
) => sse(AGENT, '/projects/overview/stream', onEvent, signal)

/** Push a checkout's branch into the principal repo. */
export const checkoutSync = (project: string, name: string) =>
  post<Record<string, unknown>>(
    AGENT,
    `/projects/${encodeURIComponent(project)}/checkouts/${encodeURIComponent(name)}/sync`
  )

/** Merge a checkout's branch onto the principal repo's default
 * branch (agent_to_source + switch_to_target). */
export const checkoutMerge = (project: string, name: string) =>
  post<Record<string, unknown>>(
    AGENT,
    `/projects/${encodeURIComponent(project)}/checkouts/${encodeURIComponent(name)}/merge`
  )

/** Publish the checkout's branch under its namespaced ref and
 * merge it onto the principal repo's default branch. */
export const checkoutFinalize = (project: string, name: string) =>
  post<Record<string, unknown>>(
    AGENT,
    `/projects/${encodeURIComponent(project)}/checkouts/${encodeURIComponent(name)}/finalize`
  )

/** Return the checkout to the synced default branch and drop the
 * lane's already-merged local branches — the manual
 * return-to-main. */
export const checkoutCleanup = (project: string, name: string) =>
  post<Record<string, unknown>>(
    AGENT,
    `/projects/${encodeURIComponent(project)}/checkouts/${encodeURIComponent(name)}/cleanup`
  )

/** Shelve a checkout's uncommitted work onto an
 * `archive-dirty/<branch>/<n>` branch. */
export const checkoutArchiveDirty = (project: string, name: string) =>
  post<{ archive_branch?: string }>(
    AGENT,
    `/projects/${encodeURIComponent(project)}/checkouts/${encodeURIComponent(name)}/archive-dirty`
  )
