import { defineStore } from 'pinia'
import { computed, reactive, ref, watch } from 'vue'
import { agent } from '../services/api'
import { useConversationsStore } from './conversations'
import { useUiStore } from './ui'
import type { PlanGroup, PlanInfo } from '../types'

/** Plan file path -> short human name: dashes/underscores become
 * spaces, `.md` dropped (`live-message-tts.md` -> `live message tts`). */
export function planDisplayName(path: string): string {
  const stem = (path.split('/').pop() ?? path).replace(/\.md$/i, '')
  return stem.replace(/[-_]+/g, ' ').trim() || stem
}

/** Op-result key for a plan row's status line (`ui.op`). */
export function planOpKey(path: string): string {
  return `plan:${path}`
}

export const usePlansStore = defineStore('plans', () => {
  const groups = ref<PlanGroup[]>([])
  const showAll = ref(false)
  const preview = ref<{ path: string; content: string } | null>(null)
  const confirming = ref<string | null>(null)
  /** Detail column body: rendered markdown (default) or the
   * highlighted raw source. */
  const viewMode = ref<'rendered' | 'raw'>('rendered')
  /** Third column showing the render beside the raw source — tied to
   * the open preview. */
  const renderOpen = ref(false)
  // A new (or closed) preview starts fresh on the rendered view.
  watch(preview, () => {
    viewMode.value = 'rendered'
    renderOpen.value = false
  })
  /** Enabled coding-agent backends + runtime default (dispatch picker). */
  const backends = ref<string[]>([])
  const defaultBackend = ref<string | null>(null)
  /** Lazy plan bodies by plans-dir name — hover previews and global
   * search read from here; best-effort, dropped on every refresh. */
  const contents = reactive(new Map<string, string>())
  const pendingContents = new Set<string>()
  /** Draft names deleted locally — the row is held in its group for a
   * beat so the green result stays readable, then the next refresh
   * drops it for real (the deferred row exit). */
  const leaving = new Set<string>()
  const ui = useUiStore()

  /** The shown conversation's groups unless "all" is toggled on. The
   * match is the group's owner `ref`: the server `current` flag names
   * the coupled conversation, so it is only a fallback for unowned
   * groups while this client is coupled. `useConversationsStore` is
   * resolved inside the getter — the lazy pattern `conversations.ts`
   * uses for `useLiveStore()`, dodging init-time store cycles. */
  const visible = computed(() => {
    if (showAll.value) return groups.value
    const convs = useConversationsStore()
    return groups.value.filter(
      (g) => g.ref === convs.current?.ref || (g.current && !convs.decoupled)
    )
  })

  /** Drafts owned by a conversation — the branch its chevron expands
   * in the conversations drawer (`ref` is null for archive/unscoped
   * groups, which no conversation lists). */
  function plansFor(ref: string): PlanInfo[] {
    return groups.value
      .filter((g) => g.ref === ref)
      .flatMap((g) => g.plans)
  }

  async function refresh() {
    const next = (await agent.plans()).groups
    // Rows mid-exit (deleted moments ago, result still flashing) keep
    // their slot until the hold timer clears them.
    if (leaving.size) {
      for (const g of groups.value) {
        for (const p of g.plans) {
          if (!leaving.has(p.name)) continue
          const ng = next.find((x) => x.ref === g.ref)
          if (ng && !ng.plans.some((x) => x.name === p.name)) {
            ng.plans.splice(
              Math.min(g.plans.indexOf(p), ng.plans.length),
              0,
              p
            )
          }
        }
      }
    }
    groups.value = next
    contents.clear()
  }

  /** Fetch a plan's markdown into `contents` once — concurrent
   * callers share the in-flight request, failures are silent (the
   * preview stays on its loading label). */
  function peek(name: string) {
    if (contents.has(name) || pendingContents.has(name)) return
    pendingContents.add(name)
    void agent
      .planContent(name)
      .then((res) => contents.set(name, res.content))
      .catch(() => {})
      .finally(() => pendingContents.delete(name))
  }

  async function refreshBackends() {
    try {
      const res = await agent.agentBackends()
      backends.value = res.enabled ?? []
      defaultBackend.value = res.default ?? null
    } catch {
      // Older server without the endpoint — dispatch uses its default.
      backends.value = []
      defaultBackend.value = null
    }
  }

  async function open(p: PlanInfo) {
    // Re-clicking the open row closes the detail instead of
    // re-fetching it; a different row still switches the preview.
    if (preview.value?.path === p.path) {
      preview.value = null
      return
    }
    try {
      const res = await agent.planContent(p.name)
      preview.value = { path: p.path, content: res.content }
    } catch (e) {
      ui.toast(`Open plan failed: ${e}`, 'error')
    }
  }

  /** Two-step dispatch: first call arms, second executes. */
  async function dispatch(
    path: string,
    project?: string | null,
    backend?: string | null,
    model?: string | null
  ) {
    if (confirming.value !== path) {
      confirming.value = path
      return false
    }
    confirming.value = null
    const res = await ui.track(
      agent.dispatch(path, project ?? undefined, backend ?? undefined, {
        model: model || undefined,
      }),
      {
        pending: `Dispatching ${planDisplayName(path)}…`,
        ok: `Dispatched ${planDisplayName(path)}${
          project ? ` → ${project}` : ''
        }${backend ? ` (${backend}${model ? ` · ${model}` : ''})` : ''}`,
        title: `Dispatch ${planDisplayName(path)}`,
        key: planOpKey(path),
        refs: { project: project ?? null, plan_path: path },
      }
    )
    if (res === undefined) return false
    await refresh()
    return true
  }

  /** Associate a draft with a project — the dispatch default and the
   * drawers' group/filter dimension; `null` clears it. Server-side
   * registry validation rejects unknown names. */
  async function setProject(planPath: string, project: string | null) {
    const res = await agent.setPlanProject(planPath, project)
    const hit = groups.value
      .flatMap((g) => g.plans)
      .find((p) => p.path === planPath)
    if (hit) hit.project = res.project ?? null
    await refresh()
    return res
  }

  /** Delete a draft file — the row is held briefly so the green
   * result is readable before it exits. */
  async function remove(name: string) {
    const info = groups.value
      .flatMap((g) => g.plans)
      .find((p) => p.name === name)
    const label = info?.path.split('/').pop() ?? name
    const res = await ui.track(agent.deletePlan(name), {
      pending: `Deleting ${label}…`,
      ok: `Deleted ${label}`,
      title: `Delete ${label}`,
      key: info ? planOpKey(info.path) : undefined,
      refs: { plan_path: info?.path ?? null },
    })
    if (res === undefined) return false
    if (preview.value?.path === info?.path) preview.value = null
    leaving.add(name)
    setTimeout(() => {
      leaving.delete(name)
      void refresh()
    }, 800)
    await refresh()
    return true
  }

  return {
    groups,
    showAll,
    visible,
    plansFor,
    preview,
    viewMode,
    renderOpen,
    confirming,
    backends,
    defaultBackend,
    contents,
    peek,
    refresh,
    refreshBackends,
    open,
    dispatch,
    setProject,
    remove,
  }
})
