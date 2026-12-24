import { defineStore } from 'pinia'
import { computed, reactive, ref, watch } from 'vue'
import { agent } from '../services/api'
import { storage } from '../services/storage'
import { mentionLabel, type FileMention, type ProjectInfo } from '../types'
import { usePlansStore } from './plans'

/** Pseudo-project name for plan drafts (files of the secretary store,
 * not a checkout) — mirrors `bluedirector/mentions.py` PLANS_PROJECT. */
export const PLANS_PROJECT = '#plans'

const SCOPES_KEY = 'blueclient.mentions.scopes'
const CHIPS_KEY = 'blueclient.mentions.chips'

/** Per-conversation mention scope — the two picker fields (project,
 * then dir/file) plus their pin flags. A pinned field survives the
 * `mentions` drawer closing and the `@` popup's chip inserts; an
 * unpinned field resets when the popup is done. */
export interface MentionScope {
  project: string | null
  path: string | null
  pinnedProject: boolean
  pinnedPath: boolean
}

interface FilesState {
  files: string[]
  truncated: boolean
  loading: boolean
  error?: string
}

export interface FileContent {
  lines: string[]
  total: number
  truncated: boolean
  loading: boolean
  error?: string
}

function loadScopes(): Record<string, MentionScope> {
  const parsed = storage.getJson<Record<string, MentionScope>>(SCOPES_KEY)
  return parsed && typeof parsed === 'object' ? parsed : {}
}

function loadChips(): Record<string, FileMention[]> {
  const parsed = storage.getJson<Record<string, FileMention[]>>(CHIPS_KEY)
  return parsed && typeof parsed === 'object' ? parsed : {}
}

/** File-mention state: the per-conversation pick scope + pending
 * chips, and the server data the pickers browse (project list, file
 * listings, file contents). Scope and chips persist to localStorage —
 * they are the composer's other half of its draft. */
export const useMentionsStore = defineStore('mentions', () => {
  const scopes = reactive<Record<string, MentionScope>>(loadScopes())
  const chips = reactive<Record<string, FileMention[]>>(loadChips())
  const projects = ref<ProjectInfo[]>([])
  let projectsLoading: Promise<unknown> | null = null
  const files = reactive(new Map<string, FilesState>())
  const contents = reactive(new Map<string, FileContent>())

  watch(scopes, () => storage.setJson(SCOPES_KEY, scopes))
  watch(chips, () => storage.setJson(CHIPS_KEY, chips))

  /** The scope for a conversation — created empty on demand (never
   * null once touched so field edits stay reactive). */
  function scope(ref: string | null | undefined): MentionScope {
    const key = ref ?? 'none'
    let s = scopes[key]
    if (!s) {
      scopes[key] = {
        project: null,
        path: null,
        pinnedProject: false,
        pinnedPath: false,
      }
      s = scopes[key] // the reactive proxy — see `paths`
    }
    return s
  }

  /** Merge a partial into the conversation's scope (a picker edit). */
  function setScope(
    ref: string | null | undefined,
    patch: Partial<MentionScope>
  ) {
    Object.assign(scope(ref), patch)
  }

  /** A chip insert settles the mention: unpinned scope fields drop
   * back so the next `@` starts where the pins left it. */
  function settle(ref: string | null | undefined) {
    const s = scopes[ref ?? 'none']
    if (!s) return
    if (!s.pinnedPath) s.path = null
    if (!s.pinnedProject) s.project = null
  }

  /** The mention chips pending on a conversation's draft. */
  function chipsFor(ref: string | null | undefined): FileMention[] {
    return ref ? chips[ref] ?? [] : []
  }

  function addChip(ref: string | null | undefined, m: FileMention) {
    if (!ref) return
    chips[ref] = [...(chips[ref] ?? []), m]
  }

  function removeChip(ref: string | null | undefined, index: number) {
    const list = chips[ref ?? 'none']
    if (!list) return
    chips[ref ?? 'none'] = list.filter((_, i) => i !== index)
  }

  /** Drain the chips for a send — returns the payload then clears. */
  function takeChips(ref: string | null | undefined): FileMention[] {
    const list = ref ? chips[ref] ?? [] : []
    if (ref) delete chips[ref]
    return list
  }

  /** Put chips back after a failed send (bus down) — they prepend
   * whatever accumulated since. */
  function restoreChips(
    ref: string | null | undefined,
    ms: FileMention[]
  ) {
    if (!ref || !ms.length) return
    chips[ref] = [...ms, ...(chips[ref] ?? [])]
  }

  /** Fallback prompt text for a mentions-only send — the chip labels
   * as `@…` tokens so the stored user message isn't empty. */
  function hintText(ms: FileMention[]): string {
    return ms.map((m) => `@${mentionLabel(m)}`).join(' ')
  }

  /** Every pickable project — real projects plus the `#plans`
   * pseudo-project when plan drafts exist. */
  const projectNames = computed(() => {
    const names = projects.value.map((p) => p.name)
    return usePlansStore().groups.some((g) => g.plans.length)
      ? [PLANS_PROJECT, ...names]
      : names
  })

  async function loadProjects(force = false) {
    if (projectsLoading && !force) return projectsLoading
    projectsLoading = agent.projects().then((r) => {
      projects.value = r.projects
    })
    try {
      await projectsLoading
    } finally {
      projectsLoading = null
    }
  }

  /** Kind a mention under `project` takes. */
  const kindOf = (project: string) =>
    project === PLANS_PROJECT ? 'plan' : 'file'

  /** Plan-draft paths under the `#plans` pseudo-project —
   * plans_dir-relative names, sorted, across every group. */
  const planNames = computed(() => {
    const out: string[] = []
    for (const g of usePlansStore().groups) {
      // `archive-general` buckets are finished work — not mentionable.
      if (g.key === 'archive-general') continue
      for (const p of g.plans) out.push(p.name)
    }
    return out.sort()
  })

  /** The mentionable paths under `project` — plan names for `#plans`,
   * the server file listing otherwise (loaded on demand). */
  function paths(project: string | null | undefined): FilesState {
    if (!project) return { files: [], truncated: false, loading: false }
    if (project === PLANS_PROJECT) {
      return { files: planNames.value, truncated: false, loading: false }
    }
    let st = files.get(project)
    if (!st) {
      files.set(project, { files: [], truncated: false, loading: false })
      // Re-read through the reactive map: returning the raw object
      // bypasses dependency tracking and a `loading` flip would never
      // re-render the picker.
      st = files.get(project)!
    }
    return st
  }

  /** Fetch (once) the file listing of a project; `force` refetches. */
  async function ensureFiles(project: string, force = false) {
    if (project === PLANS_PROJECT) return
    const st = paths(project)
    if ((st.files.length || st.loading) && !force) return
    st.loading = true
    st.error = undefined
    try {
      const r = await agent.projectFiles(project)
      st.files = r.files
      st.truncated = r.truncated
    } catch (e) {
      st.error = e instanceof Error ? e.message : String(e)
    } finally {
      st.loading = false
    }
  }

  const contentKey = (project: string, path: string) => `${project}//${path}`

  /** The content view of one mentionable file — `loading` until the
   * first fetch lands. */
  function content(project: string, path: string): FileContent {
    const key = contentKey(project, path)
    let c = contents.get(key)
    if (!c) {
      c = { lines: [], total: 0, truncated: false, loading: true }
      contents.set(key, c)
      void fetchContent(project, path)
      c = contents.get(key)! // reactive proxy — see `paths`
    }
    return c
  }

  async function fetchContent(project: string, path: string) {
    const c = contents.get(contentKey(project, path))
    if (!c) return
    c.loading = true
    c.error = undefined
    try {
      if (project === PLANS_PROJECT) {
        const r = await agent.planContent(path)
        c.lines = r.content.split('\n')
        c.total = c.lines.length
        c.truncated = false
      } else {
        const r = await agent.projectFile(project, path)
        c.lines = r.lines
        c.total = r.total_lines
        c.truncated = r.truncated
      }
    } catch (e) {
      c.error = e instanceof Error ? e.message : String(e)
    } finally {
      c.loading = false
    }
  }

  /** Directory prefixes (with trailing slash) under `project` —
   * derived from the flat file list for the level-2 picker. */
  function dirs(project: string | null | undefined): string[] {
    const seen = new Set<string>()
    for (const f of paths(project).files) {
      let i = f.indexOf('/')
      while (i >= 0) {
        seen.add(f.slice(0, i + 1))
        i = f.indexOf('/', i + 1)
      }
    }
    return [...seen].sort()
  }

  return {
    scopes,
    chips,
    projects,
    projectNames,
    planNames,
    scope,
    setScope,
    settle,
    chipsFor,
    addChip,
    removeChip,
    takeChips,
    restoreChips,
    hintText,
    loadProjects,
    kindOf,
    paths,
    ensureFiles,
    content,
    fetchContent,
    dirs,
  }
})
