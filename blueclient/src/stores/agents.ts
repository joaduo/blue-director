import { defineStore } from 'pinia'
import { ref } from 'vue'
import { agent } from '../services/api'
import { planDisplayName } from './plans'
import { useUiStore } from './ui'
import type { AgentBackendModels, AgentSession, ProjectInfo } from '../types'

/** Op-result key for a session row's status line (`ui.op`). */
export function agentOpKey(ref: string): string {
  return `agent:${ref}`
}

export const useAgentsStore = defineStore('agents', () => {
  const items = ref<AgentSession[]>([])
  const projects = ref<ProjectInfo[]>([])
  /** Model catalog per enabled backend (`GET /agents/models`); empty
   * on older servers without the endpoint. */
  const models = ref<Record<string, AgentBackendModels>>({})
  /** blue_ids deleted locally — the row is held in the list for a
   * beat so the green result stays readable, then the next refresh
   * drops it for real (the deferred row exit). */
  const leaving = new Set<string>()
  let modelsInFlight: Promise<void> | null = null

  /** Row title like the drawer's: the assigned plan's name first. */
  function titleOf(s: AgentSession): string {
    if (s.plan_path) return planDisplayName(s.plan_path)
    return s.name || s.title || s.blue_id
  }

  async function refresh() {
    const fresh = (await agent.agentSessions()).sessions
    if (leaving.size) {
      const live = new Set(fresh.map((s) => s.blue_id))
      items.value = [
        ...items.value.filter(
          (s) => leaving.has(s.blue_id) && !live.has(s.blue_id)
        ),
        ...fresh,
      ]
    } else {
      items.value = fresh
    }
  }

  async function refreshProjects() {
    projects.value = (await agent.projects()).projects
  }

  /** Re-fetch the model catalog; concurrent callers share one request,
   * failures leave the pickers hidden (backend default applies). */
  function refreshModels(): Promise<void> {
    if (modelsInFlight) return modelsInFlight
    modelsInFlight = agent
      .agentModels()
      .then((res) => {
        models.value = res.models ?? {}
      })
      .catch(() => {})
      .finally(() => {
        modelsInFlight = null
      })
    return modelsInFlight
  }

  /** Switch a session's model; mirrors the result into the session
   * list. Throws the API error (invalid_model, session_busy…). */
  async function setModel(ref: string, model: string) {
    const res = await agent.agentSetModel(ref, model)
    const s = items.value.find((x) => x.blue_id === ref)
    if (s) s.model = res.model
    return res
  }

  async function send(ref: string, text: string) {
    await agent.agentMessage(ref, text)
    await refresh()
  }

  async function interrupt(ref: string) {
    const res = await useUiStore().track(agent.agentInterrupt(ref), {
      pending: `Interrupting ${ref}…`,
      ok: `Interrupted ${ref}`,
      title: `Interrupt ${ref}`,
      key: agentOpKey(ref),
      refs: { blueId: ref },
    })
    if (res === undefined) return false
    await refresh()
    return true
  }

  /** Session-scoped merge to main (`POST /agents/sessions/{ref}/merge`)
   * — the server resolves the session's project + checkout itself.
   * true on dispatch, false on refusal. */
  async function mergeSession(ref: string): Promise<boolean> {
    const res = await useUiStore().track(agent.agentMergeSession(ref), {
      pending: `Merging ${ref} to main…`,
      ok: `Merging ${ref} to main`,
      title: `Merge ${ref}`,
      key: agentOpKey(ref),
      refs: { blueId: ref },
    })
    return res !== undefined
  }

  /** Purge a session (`/tools/agent_delete`) — journal, index and
   * agent-side state. The row is held briefly so the green result is
   * readable before it exits. */
  async function remove(ref: string) {
    const s = items.value.find((x) => x.blue_id === ref)
    const name = s ? titleOf(s) : ref
    const res = await useUiStore().track(agent.agentDelete(ref), {
      pending: `Deleting ${name}…`,
      ok: `Deleted ${name}`,
      title: `Delete ${name}`,
      key: agentOpKey(ref),
      refs: { blueId: ref },
    })
    if (res === undefined) return false
    leaving.add(ref)
    setTimeout(() => {
      leaving.delete(ref)
      void refresh()
    }, 800)
    await refresh()
    return true
  }

  return {
    items,
    projects,
    models,
    refresh,
    refreshProjects,
    refreshModels,
    setModel,
    send,
    interrupt,
    mergeSession,
    remove,
  }
})
