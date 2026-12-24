<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { FileText, Folder, Pin, PinOff } from 'lucide-vue-next'
import { useMentionsStore } from '../../stores/mentions'
import type { FileMention } from '../../types'

/** The `@` flow's floating panel — two stacked scope fields (project,
 * then dir/file) with pins, over a filtered candidate list. The
 * composer's `@query` filters the active field; the inputs are also
 * directly editable. Scope state lives in the mentions store — the
 * drawer edits the same fields. */
const props = defineProps<{
  /** Conversation the scope/chips belong to. */
  convRef: string | null
  /** Text typed after the `@` while the caret stays adjacent —
   * filters the active field. */
  query: string
}>()
const emit = defineEmits<{
  /** A file/plan was chosen — the composer chips it. */
  pick: [mention: FileMention]
  /** A scope level advanced (project or dir picked) — the composer
   * collapses the typed `@query` back to a bare `@`. */
  advance: []
  close: []
}>()

const mentions = useMentionsStore()
const scope = computed(() => mentions.scope(props.convRef))
void mentions.loadProjects()

/** Which field the `@query` types into: project until one is picked,
 * then the path. Clicking a field flips it. */
const stage = ref<'project' | 'path'>(
  scope.value.project ? 'path' : 'project'
)

/** `path:N` / `path:N-M` suffix — the inline range syntax. */
const RANGE_RE = /^(.*?):(\d+)(?:-(\d+))?$/

interface Item {
  key: string
  kind: 'project' | 'dir' | 'file'
  /** Row label — a project name, a dir remainder or a file's
   * scope-relative path. */
  text: string
  /** Full value (project name, project-relative dir/file path). */
  value: string
  range?: { start: number; end?: number }
}

const highlight = ref(0)

function match(text: string, q: string): boolean {
  return !q || text.toLowerCase().includes(q.toLowerCase())
}

const projectItems = computed<Item[]>(() =>
  mentions.projectNames
    .filter((n) => match(n, props.query))
    .slice(0, 40)
    .map((n) => ({ key: `p:${n}`, kind: 'project', text: n, value: n }))
)

/** Dirs + files under the scoped project filtered by the query —
 * when scope.path is a dir prefix, candidates are relative to it. */
const pathItems = computed<Item[]>(() => {
  const project = scope.value.project
  if (!project) return []
  const prefix = scope.value.path?.endsWith('/') ? scope.value.path : ''
  const q = props.query
  const out: Item[] = []
  const range = q.match(RANGE_RE)
  const fileQ = range?.[1] ?? q
  for (const d of mentions.dirs(project)) {
    if (d === prefix || !d.startsWith(prefix)) continue
    const rest = d.slice(prefix.length)
    if (!rest || !match(rest, q)) continue
    out.push({
      key: `d:${d}`,
      kind: 'dir',
      text: rest.replace(/\/$/, '') + '/',
      value: d,
    })
  }
  for (const f of mentions.paths(project).files) {
    if (!f.startsWith(prefix)) continue
    const rest = f.slice(prefix.length)
    if (!match(rest, fileQ)) continue
    // `name:N(-M)` — when the pre-colon part resolves to this file,
    // the row carries the range.
    const ranged = range && rest === fileQ ? range : null
    out.push({
      key: `f:${f}`,
      kind: 'file',
      text: rest,
      value: f,
      ...(ranged
        ? {
            range: {
              start: Number(ranged[2]),
              end: ranged[3] ? Number(ranged[3]) : undefined,
            },
          }
        : {}),
    })
  }
  // Files first while a range is typed (the dir list stays on top
  // only for browsing); cap the whole panel.
  return out.slice(0, 60)
})

const items = computed(() =>
  stage.value === 'project' ? projectItems.value : pathItems.value
)
const filesLoading = computed(
  () => stage.value === 'path' && mentions.paths(scope.value.project).loading
)
const filesError = computed(
  () =>
    stage.value === 'path'
      ? mentions.paths(scope.value.project).error
      : undefined
)

watch(
  () => scope.value.project,
  (p) => {
    if (p) {
      stage.value = 'path'
      void mentions.ensureFiles(p)
    } else {
      stage.value = 'project'
    }
  }
)
watch(items, () => {
  if (highlight.value >= items.value.length) highlight.value = 0
})

function pickProject(name: string) {
  mentions.setScope(props.convRef, { project: name, path: null })
  stage.value = 'path'
  void mentions.ensureFiles(name)
  emit('advance')
}

function pickDir(dir: string) {
  mentions.setScope(props.convRef, { path: dir })
  emit('advance')
}

function mentionFor(item: Item): FileMention {
  return {
    kind: mentions.kindOf(scope.value.project ?? ''),
    project: scope.value.project ?? '',
    path: item.value,
    ...(item.range?.start != null
      ? { line_start: item.range.start, line_end: item.range.end }
      : {}),
  }
}

function activate(item: Item) {
  if (item.kind === 'project') pickProject(item.value)
  else if (item.kind === 'dir') pickDir(item.value)
  else emit('pick', mentionFor(item))
}

/** Enter picks the highlighted (or first) candidate. */
function activateTop() {
  const i = items.value[Math.min(highlight.value, items.value.length - 1)]
  if (i) activate(i)
}

/** Keyboard drive (the textarea forwards keys while open — it keeps
 * focus). Returns whether the key was handled. */
function onKey(e: KeyboardEvent): boolean {
  if (e.key === 'ArrowDown') {
    highlight.value = (highlight.value + 1) % Math.max(items.value.length, 1)
  } else if (e.key === 'ArrowUp') {
    highlight.value =
      (highlight.value - 1 + items.value.length) %
      Math.max(items.value.length, 1)
  } else if (e.key === 'Tab') {
    activateTop()
  } else if (e.key === 'Enter') {
    if (!items.value.length) return false // fall through to send
    e.preventDefault()
    activateTop()
  } else if (e.key === 'Escape') {
    e.preventDefault()
    emit('close')
  } else {
    return false
  }
  e.preventDefault()
  return true
}

defineExpose({ onKey, activateTop })

/** The project field's pinned toggle — a click keeps the pick in the
 * conversation scope (unpinned fields reset after the insert). */
function toggleProjectPin() {
  mentions.setScope(props.convRef, {
    pinnedProject: !scope.value.pinnedProject,
  })
}
function togglePathPin() {
  mentions.setScope(props.convRef, { pinnedPath: !scope.value.pinnedPath })
}

const projectInput = ref<HTMLInputElement | null>(null)
const pathInput = ref<HTMLInputElement | null>(null)
</script>

<template>
  <div
    class="absolute bottom-full left-0 right-0 z-40 mb-1 rounded-lg border border-zinc-700 bg-zinc-900 shadow-xl"
    data-testid="mention-popup"
    @keydown="onKey"
  >
    <div class="flex items-center gap-1 border-b border-zinc-800 px-2 py-1.5">
      <span class="text-[10px] uppercase tracking-wider text-zinc-600"
        >in</span
      >
      <input
        ref="projectInput"
        :value="scope.project ?? ''"
        :placeholder="
          stage === 'project' ? 'project…' : (scope.project ?? 'project…')
        "
        readonly
        class="min-w-0 flex-1 rounded bg-transparent px-1 py-0.5 text-xs text-zinc-200 outline-none placeholder:text-zinc-600"
        :class="stage === 'project' ? 'ring-1 ring-sky-500/40' : ''"
        title="Mention scope — the project the file comes from"
        @focus="stage = 'project'"
        @click="stage = 'project'"
      />
      <button
        class="rounded p-0.5 transition-colors hover:bg-zinc-800"
        :class="scope.pinnedProject ? 'text-amber-400' : 'text-zinc-600'"
        :title="
          scope.pinnedProject
            ? 'Unpin the project — clears after the next mention'
            : 'Pin the project — stays for further mentions'
        "
        data-testid="mention-pin-project"
        @click="toggleProjectPin"
      >
        <component :is="scope.pinnedProject ? Pin : PinOff" class="h-3 w-3" />
      </button>
    </div>
    <div class="flex items-center gap-1 border-b border-zinc-800 px-2 py-1.5">
      <span class="text-[10px] uppercase tracking-wider text-zinc-600"
        >file</span
      >
      <input
        ref="pathInput"
        :value="scope.path ?? ''"
        :placeholder="
          scope.project ? 'dir/ or file[:N-M]…' : 'pick a project first'
        "
        readonly
        class="min-w-0 flex-1 rounded bg-transparent px-1 py-0.5 text-xs text-zinc-200 outline-none placeholder:text-zinc-600"
        :class="stage === 'path' ? 'ring-1 ring-sky-500/40' : ''"
        :title="
          'Mention scope — a directory to browse, a file to reference ' +
          '(append :N or :N-M for a line range)'
        "
        @focus="scope.project && (stage = 'path')"
        @click="scope.project && (stage = 'path')"
      />
      <button
        class="rounded p-0.5 transition-colors hover:bg-zinc-800"
        :class="scope.pinnedPath ? 'text-amber-400' : 'text-zinc-600'"
        :title="
          scope.pinnedPath
            ? 'Unpin the dir/file — clears after the next mention'
            : 'Pin the dir/file — stays for further mentions'
        "
        data-testid="mention-pin-path"
        @click="togglePathPin"
      >
        <component :is="scope.pinnedPath ? Pin : PinOff" class="h-3 w-3" />
      </button>
    </div>
    <div class="max-h-56 overflow-y-auto py-0.5">
      <div
        v-if="filesLoading"
        class="px-3 py-2 text-[11px] text-zinc-600"
      >
        listing files…
      </div>
      <div
        v-else-if="filesError"
        class="px-3 py-2 text-[11px] text-red-400/80"
      >
        {{ filesError }}
      </div>
      <div
        v-else-if="!items.length"
        class="px-3 py-2 text-[11px] text-zinc-600"
      >
        {{
          stage === 'project'
            ? 'no matching projects'
            : 'no matching files'
        }}
      </div>
      <button
        v-for="(item, i) in items"
        :key="item.key"
        class="flex w-full items-center gap-2 px-3 py-1 text-left text-xs transition-colors"
        :class="
          i === highlight
            ? 'bg-sky-500/15 text-sky-200'
            : 'text-zinc-300 hover:bg-zinc-800'
        "
        @mouseenter="highlight = i"
        @click="activate(item)"
      >
        <component
          :is="
            item.kind === 'dir'
              ? Folder
              : item.kind === 'project'
                ? Folder
                : FileText
          "
          class="h-3.5 w-3.5 shrink-0"
          :class="item.kind === 'file' ? 'text-zinc-500' : 'text-amber-400/70'"
        />
        <span class="min-w-0 flex-1 truncate font-mono">{{ item.text }}</span>
        <span
          v-if="item.range"
          class="shrink-0 font-mono text-[10px] text-sky-400/80"
          >:{{ item.range.start
          }}{{ item.range.end ? `-${item.range.end}` : '' }}</span
        >
      </button>
    </div>
  </div>
</template>
