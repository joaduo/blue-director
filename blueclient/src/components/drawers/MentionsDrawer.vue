<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { FileText, Folder, Pin, PinOff, Search } from 'lucide-vue-next'
import DrawerShell from '../ui/DrawerShell.vue'
import { useConversationsStore } from '../../stores/conversations'
import { useMentionsStore } from '../../stores/mentions'
import { mentionLabel, type FileMention } from '../../types'

/** The mentions drawer — three stacked fields: project, dir/file
 * scope, and a filter that lists candidates to chip. When the scope
 * is a file the body switches to the file's content with a
 * click-line range picker. Scope and chips live in the mentions
 * store — the composer's `@` popup edits the same fields, so both
 * stay in sync. */
const emit = defineEmits<{ close: [] }>()

const convs = useConversationsStore()
const mentions = useMentionsStore()
const convRef = computed(() => convs.current?.ref ?? null)
const scope = computed(() => mentions.scope(convRef.value))
void mentions.loadProjects()

/** Which of the two scope fields is showing its candidate rows. */
const focused = ref<'project' | 'path' | null>(null)
/** The filter field's text. */
const filter = ref('')

/** `N` / `N-M` typed into the filter while a file is scoped —
 * offers the line range as a result row. */
const RANGE_ONLY_RE = /^(\d+)(?:-(\d+))?$/

const filesState = computed(() => mentions.paths(scope.value.project))

watch(
  () => scope.value.project,
  (p) => {
    if (p) void mentions.ensureFiles(p)
  },
  { immediate: true }
)

/** scope.path resolves to a real file → the body shows its content
 * and the filter field picks line ranges. */
const scopedFile = computed(() => {
  const p = scope.value.path
  if (!p || p.endsWith('/')) return null
  return filesState.value.files.includes(p) ? p : null
})
/** Directory prefix the listing/filters run under. */
const dirPrefix = computed(() =>
  scope.value.path?.endsWith('/') ? scope.value.path : ''
)

function match(text: string, q: string): boolean {
  return !q || text.toLowerCase().includes(q.toLowerCase())
}

const projectRows = computed(() => mentions.projectNames.slice(0, 40))

/** Field-2 candidates: dirs + files under the current prefix. */
const pathRows = computed(() => {
  const project = scope.value.project
  if (!project) return []
  const prefix = dirPrefix.value
  const rows: { key: string; dir: boolean; text: string; value: string }[] = []
  for (const d of mentions.dirs(project)) {
    if (d === prefix || !d.startsWith(prefix)) continue
    const rest = d.slice(prefix.length)
    if (!rest) continue
    rows.push({ key: `d:${d}`, dir: true, text: rest.replace(/\/$/, '') + '/', value: d })
  }
  for (const f of filesState.value.files) {
    if (!f.startsWith(prefix)) continue
    rows.push({ key: `f:${f}`, dir: false, text: f.slice(prefix.length), value: f })
  }
  return rows.slice(0, 80)
})

/** Field-3 results — files under the scope matching the filter;
 * click chips them. */
const fileRows = computed(() => {
  const prefix = dirPrefix.value
  return filesState.value.files
    .filter((f) => f.startsWith(prefix) && match(f, filter.value))
    .slice(0, 60)
})

/** A `N-M` filter while a file is scoped → a lines-range row. */
const rangeRow = computed(() => {
  const m = filter.value.match(RANGE_ONLY_RE)
  if (!scopedFile.value || !m) return null
  const start = Number(m[1])
  const end = m[2] ? Number(m[2]) : start
  return { start, end: Math.max(start, end) }
})

/** The scoped file's content for the range picker. */
const fileContent = computed(() =>
  scopedFile.value && scope.value.project
    ? mentions.content(scope.value.project, scopedFile.value)
    : null
)

/** Click-line range selection inside the file view: first click
 * anchors, second closes the range; a click on the set range clears
 * it. */
const lineAnchor = ref<number | null>(null)
const lineEnd = ref<number | null>(null)
watch(scopedFile, () => {
  lineAnchor.value = null
  lineEnd.value = null
})

function clickLine(n: number) {
  if (lineAnchor.value == null || lineEnd.value != null) {
    lineAnchor.value = n
    lineEnd.value = null
  } else {
    lineEnd.value = n
  }
}
const selStart = computed(() =>
  lineAnchor.value == null
    ? null
    : Math.min(lineAnchor.value, lineEnd.value ?? lineAnchor.value)
)
const selEnd = computed(() =>
  lineAnchor.value == null
    ? null
    : Math.max(lineAnchor.value, lineEnd.value ?? lineAnchor.value)
)
function inRange(n: number): boolean {
  return selStart.value != null && n >= selStart.value && n <= selEnd.value!
}

function mentionFor(path: string, range?: { start: number; end?: number }) {
  const project = scope.value.project ?? ''
  const m: FileMention = {
    kind: mentions.kindOf(project),
    project,
    path,
    ...(range?.start != null
      ? { line_start: range.start, line_end: range.end }
      : {}),
  }
  return m
}

/** Chip a pick into the composer, then settle unpinned scope. */
function insert(m: FileMention) {
  mentions.addChip(convRef.value, m)
  mentions.settle(convRef.value)
  filter.value = ''
}

function pickProject(name: string) {
  mentions.setScope(convRef.value, { project: name, path: null })
  focused.value = 'path'
  void mentions.ensureFiles(name)
}

function pickPath(value: string) {
  mentions.setScope(convRef.value, { path: value })
  focused.value = null
}

function insertRange(range: { start: number; end?: number }) {
  if (!scopedFile.value) return
  insert(mentionFor(scopedFile.value, range))
  lineAnchor.value = null
  lineEnd.value = null
}
</script>

<template>
  <DrawerShell title="mentions" resize-key="mentions" @close="emit('close')">
    <div class="flex min-h-0 flex-1 flex-col">
      <!-- field 1: project -->
      <div class="flex items-center gap-1 border-b border-zinc-800 px-2 py-1.5">
        <span class="w-8 shrink-0 text-[10px] uppercase tracking-wider text-zinc-600">in</span>
        <input
          :value="scope.project ?? ''"
          readonly
          placeholder="project…"
          class="min-w-0 flex-1 rounded bg-transparent px-1 py-0.5 text-xs text-zinc-200 outline-none placeholder:text-zinc-600"
          :class="focused === 'project' ? 'ring-1 ring-sky-500/40' : ''"
          title="Mention scope — the project the file comes from"
          data-testid="mentions-field-project"
          @focus="focused = 'project'"
          @click="focused = 'project'"
        />
        <button
          class="rounded p-0.5 transition-colors hover:bg-zinc-800"
          :class="scope.pinnedProject ? 'text-amber-400' : 'text-zinc-600'"
          :title="
            scope.pinnedProject
              ? 'Unpin the project — clears after the next mention'
              : 'Pin the project — stays for further mentions'
          "
          @click="mentions.setScope(convRef, { pinnedProject: !scope.pinnedProject })"
        >
          <component :is="scope.pinnedProject ? Pin : PinOff" class="h-3 w-3" />
        </button>
      </div>
      <div v-if="focused === 'project'" class="max-h-40 overflow-y-auto border-b border-zinc-800 py-0.5">
        <div v-if="!projectRows.length" class="px-3 py-2 text-[11px] text-zinc-600">no projects</div>
        <button
          v-for="n in projectRows"
          :key="n"
          class="flex w-full items-center gap-2 px-3 py-1 text-left text-xs text-zinc-300 transition-colors hover:bg-zinc-800"
          @click="pickProject(n)"
        >
          <Folder class="h-3 w-3 shrink-0 text-zinc-500" />
          <span class="truncate font-mono">{{ n }}</span>
        </button>
      </div>

      <!-- field 2: dir/file scope -->
      <div class="flex items-center gap-1 border-b border-zinc-800 px-2 py-1.5">
        <span class="w-8 shrink-0 text-[10px] uppercase tracking-wider text-zinc-600">file</span>
        <input
          :value="scope.path ?? ''"
          readonly
          :placeholder="scope.project ? 'dir/ or file…' : 'pick a project first'"
          class="min-w-0 flex-1 rounded bg-transparent px-1 py-0.5 text-xs text-zinc-200 outline-none placeholder:text-zinc-600"
          :class="focused === 'path' ? 'ring-1 ring-sky-500/40' : ''"
          title="Mention scope — a directory to browse or a file to view"
          data-testid="mentions-field-path"
          @focus="scope.project && (focused = 'path')"
          @click="scope.project && (focused = 'path')"
        />
        <button
          class="rounded p-0.5 transition-colors hover:bg-zinc-800"
          :class="scope.pinnedPath ? 'text-amber-400' : 'text-zinc-600'"
          :title="
            scope.pinnedPath
              ? 'Unpin the dir/file — clears after the next mention'
              : 'Pin the dir/file — stays for further mentions'
          "
          @click="mentions.setScope(convRef, { pinnedPath: !scope.pinnedPath })"
        >
          <component :is="scope.pinnedPath ? Pin : PinOff" class="h-3 w-3" />
        </button>
      </div>
      <div
        v-if="focused === 'path'"
        class="max-h-40 overflow-y-auto border-b border-zinc-800 py-0.5"
        data-testid="mentions-scope-rows"
      >
        <div
          v-if="filesState.loading"
          class="px-3 py-2 text-[11px] text-zinc-600"
        >
          listing files…
        </div>
        <div
          v-else-if="filesState.error"
          class="px-3 py-2 text-[11px] text-red-400/80"
        >
          {{ filesState.error }}
        </div>
        <div
          v-else-if="!pathRows.length"
          class="px-3 py-2 text-[11px] text-zinc-600"
        >
          no files under this scope
        </div>
        <button
          v-for="r in pathRows"
          :key="r.key"
          class="flex w-full items-center gap-2 px-3 py-1 text-left text-xs text-zinc-300 transition-colors hover:bg-zinc-800"
          @click="pickPath(r.value)"
        >
          <component
            :is="r.dir ? Folder : FileText"
            class="h-3 w-3 shrink-0 text-zinc-500"
          />
          <span class="truncate font-mono">{{ r.text }}</span>
        </button>
      </div>

      <!-- field 3: filter / line range -->
      <div class="flex items-center gap-1 border-b border-zinc-800 px-2 py-1.5">
        <Search class="h-3 w-3 shrink-0 text-zinc-600" />
        <input
          v-model="filter"
          :placeholder="
            scopedFile
              ? 'lines: 120 or 120-145 — or click line numbers'
              : 'filter files…'
          "
          class="min-w-0 flex-1 rounded bg-transparent px-1 py-0.5 text-xs text-zinc-200 outline-none placeholder:text-zinc-600"
          :title="
            scopedFile
              ? 'Type a line or N-M range, or click line numbers in the file view'
              : 'Filter files under the scope — click a result to mention it'
          "
          data-testid="mentions-field-filter"
        />
      </div>

      <!-- body: file content + range pick, or filtered file rows -->
      <div class="min-h-0 flex-1 overflow-y-auto">
        <template v-if="scopedFile">
          <div
            v-if="fileContent?.loading"
            class="px-3 py-2 text-[11px] text-zinc-600"
          >
            loading {{ scopedFile }}…
          </div>
          <div
            v-else-if="fileContent?.error"
            class="px-3 py-2 text-[11px] text-red-400/80"
          >
            {{ fileContent.error }}
          </div>
          <template v-else>
            <div
              class="sticky top-0 flex items-center justify-between gap-2 border-b border-zinc-800 bg-zinc-900 px-3 py-1"
            >
              <span class="truncate font-mono text-[11px] text-zinc-400">{{ scopedFile }}</span>
              <div class="flex shrink-0 items-center gap-1">
                <button
                  v-if="selStart != null"
                  class="rounded border border-sky-500/40 bg-sky-500/10 px-1.5 py-0.5 text-[10px] text-sky-300 transition-colors hover:bg-sky-500/20"
                  :title="`Mention lines ${selStart}-${selEnd} of ${scopedFile}`"
                  data-testid="mentions-insert-range"
                  @click="insertRange({ start: selStart, end: selEnd ?? undefined })"
                >
                  @{{
                    mentionLabel(
                      mentionFor(scopedFile!, {
                        start: selStart,
                        end: selEnd ?? undefined,
                      })
                    )
                  }}
                </button>
                <button
                  class="rounded border border-zinc-700 px-1.5 py-0.5 text-[10px] text-zinc-400 transition-colors hover:bg-zinc-800"
                  :title="`Mention the whole file ${scopedFile}`"
                  @click="insert(mentionFor(scopedFile!))"
                >
                  @{{ mentionLabel(mentionFor(scopedFile!)) }}
                </button>
              </div>
            </div>
            <div
              v-if="rangeRow"
              class="border-b border-zinc-800 px-3 py-1"
            >
              <button
                class="rounded px-1.5 py-0.5 text-[10px] text-sky-300 transition-colors hover:bg-sky-500/15"
                :title="`Mention lines ${rangeRow.start}-${rangeRow.end} of ${scopedFile}`"
                @click="insertRange(rangeRow)"
              >
                lines {{ rangeRow.start }}–{{ rangeRow.end }}
              </button>
            </div>
            <div
              v-for="(line, i) in fileContent?.lines ?? []"
              :key="i"
              class="flex cursor-pointer gap-2 px-2 font-mono text-[11px] leading-5 transition-colors"
              :class="inRange(i + 1) ? 'bg-sky-500/15 text-sky-100' : 'text-zinc-400 hover:bg-zinc-800/60'"
              @click="clickLine(i + 1)"
            >
              <span class="w-8 shrink-0 select-none text-right text-zinc-600">{{ i + 1 }}</span>
              <span class="whitespace-pre-wrap break-all">{{ line }}</span>
            </div>
            <div
              v-if="fileContent?.truncated"
              class="px-3 py-1 text-[10px] text-zinc-600"
            >
              …truncated — the server caps file reads
            </div>
          </template>
        </template>
        <template v-else>
          <div
            v-if="!scope.project"
            class="px-3 py-2 text-[11px] text-zinc-600"
          >
            pick a project to browse its files
          </div>
          <div
            v-else-if="filesState.loading"
            class="px-3 py-2 text-[11px] text-zinc-600"
          >
            listing files…
          </div>
          <div
            v-else-if="filesState.error"
            class="px-3 py-2 text-[11px] text-red-400/80"
          >
            {{ filesState.error }}
          </div>
          <div
            v-else-if="!fileRows.length"
            class="px-3 py-2 text-[11px] text-zinc-600"
          >
            no matching files
          </div>
          <button
            v-for="f in fileRows"
            :key="f"
            class="flex w-full items-center gap-2 px-3 py-1 text-left text-xs text-zinc-300 transition-colors hover:bg-zinc-800"
            :title="`Mention ${f}`"
            @click="insert(mentionFor(f))"
          >
            <FileText class="h-3 w-3 shrink-0 text-zinc-500" />
            <span class="truncate font-mono">{{ f }}</span>
          </button>
          <div
            v-if="filesState.truncated"
            class="px-3 py-1 text-[10px] text-zinc-600"
          >
            …listing truncated by the server
          </div>
        </template>
      </div>
    </div>
  </DrawerShell>
</template>
