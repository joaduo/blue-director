import { computed, onMounted, ref, watch } from 'vue'
import { isDesktop } from './useViewport'
import { runWithToast } from './runWithToast'
import { useAgentChatsStore } from '../stores/agentChats'
import { useAgentsStore } from '../stores/agents'
import { planOpKey, usePlansStore } from '../stores/plans'
import { usePlanQueuesStore } from '../stores/planQueues'
import { useUiStore } from '../stores/ui'
import type { PlanInfo } from '../types'

/** The plan detail drawer's dispatch surface: project association,
 * backend/model pickers, dispatch/enqueue with inline feedback, and
 * the two-step draft delete. */
export function usePlanDispatch() {
  const plans = usePlansStore()
  const agents = useAgentsStore()
  const agentChats = useAgentChatsStore()
  const queues = usePlanQueuesStore()
  const ui = useUiStore()

  const project = ref<string | null>(null)
  const confirmingDelete = ref<string | null>(null)
  /** The dispatch/enqueue request in flight — buttons hold while the
   * server answers so a second click can't double-fire. */
  const inflight = ref<'dispatch' | 'enqueue' | null>(null)
  const backendMenu = ref(false)
  const modelMenu = ref(false)
  /** Backend for this dispatch — every preview starts on the server's
   * runtime default. */
  const backend = ref<string | null>(plans.defaultBackend)
  /** Model for this dispatch — null sends none (backend default). */
  const model = ref<string | null>(null)

  watch(
    () => plans.preview,
    () => {
      project.value = previewPlan.value?.project ?? null
      confirmingDelete.value = null
      backend.value = plans.defaultBackend
      model.value = null
      backendMenu.value = false
      modelMenu.value = false
    }
  )
  // Models are per backend — a backend switch falls back to its default.
  watch(backend, () => {
    model.value = null
  })
  watch(
    () => plans.defaultBackend,
    (d) => {
      if (!backend.value || !plans.backends.includes(backend.value)) {
        backend.value = d
      }
    }
  )

  // Enabled backends + running queues can change on a config reload —
  // re-ask on open.
  onMounted(() => {
    void plans.refreshBackends()
    void agents.refreshModels()
    void queues.refresh()
  })

  /** Only offer a choice when there is one to make. */
  const showBackend = computed(() => plans.backends.length > 1)

  /** Backend the dispatch will run on — the picked one, else the
   * server default, else the catalog's only backend. */
  const targetBackend = computed<string | null>(() => {
    if (showBackend.value && backend.value) return backend.value
    if (plans.defaultBackend) return plans.defaultBackend
    if (plans.backends.length === 1) return plans.backends[0]
    const keys = Object.keys(agents.models)
    return keys.length === 1 ? keys[0] : null
  })
  const backendModels = computed(() =>
    targetBackend.value ? agents.models[targetBackend.value] ?? null : null
  )
  /** Picker only when the backend has a fetched list to choose from. */
  const showModel = computed(() => !!backendModels.value?.models.length)
  const defaultModelLabel = computed(() => {
    const bm = backendModels.value
    if (!bm?.default) return 'Default'
    const name = bm.models.find((m) => m.value === bm.default)?.name
    return `Default (${name || bm.default})`
  })
  const backendTip = computed(
    () =>
      `Coding-agent backend - runs this plan (selected: ${targetBackend.value ?? '?'}, server default: ${plans.defaultBackend ?? 'unknown'})`
  )
  const modelTip = computed(() => {
    const bm = backendModels.value
    const live = bm?.live_switch
      ? 'switchable live from the agent chat'
      : 'switchable from the agent chat (reconnects the session)'
    // Icon-only trigger — the tooltip carries the hidden selected value.
    const picked = model.value
      ? (bm?.models.find((m) => m.value === model.value)?.name ?? model.value)
      : `backend default${bm?.default ? ` (${bm.default})` : ''}`
    return `Model - ${targetBackend.value ?? 'agent'} model for this dispatch (selected: ${picked}; ${live})`
  })

  /** Single-project setups dispatch without asking; with several roots
   * the user must pick the target directory explicitly — the persisted
   * association usually pre-fills it. */
  const needsProject = computed(() => agents.projects.length > 1)
  const effectiveProject = computed(() =>
    agents.projects.length === 1 && !project.value
      ? agents.projects[0].name
      : project.value
  )
  const canDispatch = computed(
    () => !needsProject.value || project.value !== null
  )

  /** PlanInfo behind the open preview (for its dispatch chip and
   * project association). */
  const previewPlan = computed<PlanInfo | null>(
    () =>
      plans.groups
        .flatMap((g) => g.plans)
        .find((p) => p.path === plans.preview?.path) ?? null
  )

  // The dropdown mirrors the persisted association — a refresh or a
  // preview opening on a draft the groups only learned about later
  // re-syncs it. `immediate` because the drawer mounts after
  // `plans.preview` is already set — the `plans.preview` watcher above
  // never sees that first transition, and without this the select would
  // open on "No project" for an already-associated draft.
  watch(
    previewPlan,
    (p) => {
      project.value = p?.project ?? null
    },
    { immediate: true }
  )
  /** The previewed draft's newest queue entry — the title marker shows
   * queued/running/finished without leaving the detail drawer. */
  const previewQueueStatus = computed(() =>
    previewPlan.value ? queues.entryForPlan(previewPlan.value) : null
  )

  /** Inline result of the last dispatch/enqueue — the tracked op's
   * status line (pending → ok → error) on the previewed plan's key. */
  const feedback = computed(() => {
    const p = previewPlan.value
    const o = p ? ui.op(planOpKey(p.path)) : null
    return o ? { kind: o.phase, text: o.text } : null
  })

  // …and picking in the dropdown writes the association back at once.
  watch(project, async (v) => {
    const p = previewPlan.value
    if (!p || v === (p.project ?? null)) return
    const res = await runWithToast(
      () => plans.setProject(p.path, v),
      'Project update'
    )
    if (res === undefined) project.value = p.project ?? null
  })

  function base(p: string) {
    return p.split('/').pop()
  }

  function pickBackend(b: string) {
    backend.value = b
    backendMenu.value = false
  }

  function pickModel(v: string | null) {
    model.value = v
    modelMenu.value = false
  }

  /** Jumping to the agent chat stacks its column right of the plan
   * browsing on desktop — the preview stays browsable beside it. Below
   * sm it keeps the collapse: the whole column stack folds to reveal
   * the chat (the `ui.drawer` watcher already clears `preview`). */
  function openAgentChat(p: PlanInfo) {
    const d = p.dispatch
    if (!d?.blue_id) return
    const s = agents.items.find((x) => x.blue_id === d.blue_id)
    const opened = agentChats.toggleChat(
      s ?? {
        blue_id: d.blue_id,
        agent: d.agent,
        plan_path: p.path,
        title: base(p.path),
      }
    )
    if (opened && !isDesktop()) {
      ui.drawer = null
      plans.preview = null
    }
  }

  async function dispatch(path: string) {
    if (!canDispatch.value || inflight.value) return
    const chosenModel = showModel.value ? model.value : null
    inflight.value = 'dispatch'
    try {
      // The tracked dispatch reports its own outcome (toast, the
      // plan's op status that `feedback` reads, a drawer entry) —
      // false means armed-for-confirm or failed.
      await plans.dispatch(
        path,
        effectiveProject.value,
        showBackend.value ? backend.value : null,
        chosenModel
      )
    } finally {
      inflight.value = null
    }
  }

  /** One-click enqueue onto the selected project — the server resolves
   * the lane (`<project>:main`), chains behind a live head or
   * auto-dispatches when idle. The picker's project is required, a
   * running worker is not. */
  async function enqueue() {
    if (!plans.preview || !canEnqueue.value || inflight.value) return
    const chosenModel = showModel.value ? model.value : null
    const path = plans.preview.path
    inflight.value = 'enqueue'
    try {
      // The tracked enqueue reports its own outcome, including the
      // queued-but-dispatch-failed case.
      await queues.enqueueOnProject(path, effectiveProject.value!, {
        agent: showBackend.value ? backend.value : null,
        model: chosenModel,
      })
    } finally {
      inflight.value = null
    }
  }

  const canEnqueue = computed(() => !!effectiveProject.value)
  const enqueueTip = computed(() =>
    canEnqueue.value
      ? `Enqueue on ${effectiveProject.value} — chains behind the lane's head, or dispatches at once when idle`
      : 'Enqueue — pick a project first'
  )

  function toggleView() {
    plans.viewMode = plans.viewMode === 'rendered' ? 'raw' : 'rendered'
  }

  /** Side-by-side reading: the render moves to a third column and this
   * one flips to the raw source; closing it keeps the raw view. */
  function toggleRenderColumn() {
    plans.renderOpen = !plans.renderOpen
    if (plans.renderOpen) plans.viewMode = 'raw'
  }

  /** Two-step delete: first click arms (icon turns red), second removes
   * the draft file. Never window.confirm — sandboxed iframes block it. */
  async function removePlan(p: PlanInfo) {
    if (confirmingDelete.value !== p.path) {
      confirmingDelete.value = p.path
      return
    }
    confirmingDelete.value = null
    // The tracked remove reports its own outcome.
    await plans.remove(p.name)
  }

  return {
    project,
    confirmingDelete,
    inflight,
    feedback,
    backendMenu,
    modelMenu,
    backend,
    model,
    showBackend,
    targetBackend,
    backendModels,
    showModel,
    defaultModelLabel,
    backendTip,
    modelTip,
    needsProject,
    canDispatch,
    previewPlan,
    previewQueueStatus,
    canEnqueue,
    enqueueTip,
    base,
    pickBackend,
    pickModel,
    openAgentChat,
    dispatch,
    enqueue,
    toggleView,
    toggleRenderColumn,
    removePlan,
  }
}
