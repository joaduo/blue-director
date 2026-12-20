import { AGENT, get } from './api/http'
import * as conversationApi from './api/conversations'
import * as agentApi from './api/agents'
import * as bookmarkApi from './api/bookmarks'
import * as planApi from './api/plans'
import * as projectApi from './api/projects'

// The API surface is split by domain under services/api/; this file
// composes the per-domain endpoint functions into the `agent` facade
// call sites already use, so nothing outside this directory churns.
// Bus-event → store contract: docs/reference/event-bus.md.

/** Which checkout the running stack came from — `GET /version`
 * (`bluedirector/version.py`): `{sha, branch, date, dirty?}` frozen at
 * first call, so it describes the booted process, not the current
 * checkout. */
export interface VersionInfo {
  sha: string
  branch: string
  /** Commit date, ISO 8601 (`git show --format=%cI`) or "unknown". */
  date: string
  dirty?: boolean
}

export const agent = {
  ...conversationApi,
  ...agentApi,
  ...bookmarkApi,
  ...planApi,
  ...projectApi,
  health: () => get<{ ok: boolean }>(AGENT, '/health'),
  version: () => get<VersionInfo>(AGENT, '/version'),
}

export { ApiError, apiErrorText } from './api/http'
export type { Bookmark } from './api/bookmarks'
export type {
  ConversationIdentity,
  ForkMessage,
  ModeConflict,
  SessionIdentity,
} from './api/conversations'
export { voice } from './api/voice'
export type { ForwardedTake, TranscriptResult } from './api/voice'
