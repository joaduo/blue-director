<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import {
  Bot,
  FileText,
  FolderGit2,
  MessagesSquare,
  Search,
} from 'lucide-vue-next'
import DrawerShell from '../ui/DrawerShell.vue'
import { isDesktop } from '../../composables/useViewport'
import { agent } from '../../services/api'
import { formatDateTime } from '../../utils/format'
import {
  useAgentChatsStore,
  type AgentChatRef,
} from '../../stores/agentChats'
import { useAgentsStore } from '../../stores/agents'
import { useConversationsStore } from '../../stores/conversations'
import { planDisplayName, usePlansStore } from '../../stores/plans'
import { useProjectTreeStore } from '../../stores/projectTree'
import { useSettingsStore } from '../../stores/settings'
import { useUiStore } from '../../stores/ui'

const emit = defineEmits<{ close: [] }>()

const plans = usePlansStore()
const tree = useProjectTreeStore()
const convs = useConversationsStore()
const agents = useAgentsStore()
const agentChats = useAgentChatsStore()
const settings = useSettingsStore()
const ui = useUiStore()

const query = ref('')
const input = ref<HTMLInputElement | null>(null)

type ConvDeep = Awaited<
  ReturnType<typeof agent.searchConversations>
>['results']
type AgentDeep = Awaited<
  ReturnType<typeof agent.searchAgentSessions>
>['results']

const convDeep = ref<ConvDeep>([])
const agentDeep = ref<AgentDeep>([])
const deepLoading = ref(false)

/** What the results actually filter on — the raw query debounced so
 * plan-body greps and server scans don't run per keystroke. */
const settled = ref('')
let debounce: ReturnType<typeof setTimeout> | null = null
let generation = 0

watch(query, (v) => {
  if (debounce) clearTimeout(debounce)
  debounce = setTimeout(() => {
    settled.value = v.trim()
    void deepSearch()
  }, 250)
})

// Plan bodies are default scope here: kick the lazy content fetches
// once a query is on (the store's contents map dedupes requests).
watch(settled, (q) => {
  if (!q) return
  for (const g of plans.groups) for (const p of g.plans) plans.peek(p.name)
})

/** Opt-in server scans — each scope is its own endpoint so the slow
 * path only runs for the toggles the user armed. */
async function deepSearch() {
  const q = settled.value
  const gen = ++generation
  const wantConv = settings.searchDeepConversations
  const wantAgent = settings.searchDeepAgents
  if (!q || (!wantConv && !wantAgent)) {
    convDeep.value = []
    agentDeep.value = []
    return
  }
  deepLoading.value = true
  const [c, a] = await Promise.allSettled([
    wantConv ? agent.searchConversations(q) : Promise.resolve(null),
    wantAgent ? agent.searchAgentSessions(q) : Promise.resolve(null),
  ])
  if (gen !== generation) return
  convDeep.value = c.status === 'fulfilled' && c.value ? c.value.results : []
  agentDeep.value =
    a.status === 'fulfilled' && a.value ? a.value.results : []
  deepLoading.value = false
}

watch(
  () => [settings.searchDeepConversations, settings.searchDeepAgents],
  () => void deepSearch()
)

/** Client twin of the server's text_hit — match centered in a
 * ~chars-long window, whitespace folded, ellipsized when clipped. */
function snippetAround(
  text: string,
  q: string,
  chars = 150
): string | null {
  const i = text.toLowerCase().indexOf(q)
  if (i < 0) return null
  const start = Math.max(0, i - Math.floor((chars - q.length) / 2))
  const end = Math.min(text.length, start + chars)
  const head = Math.max(0, end - chars)
  const s = text.slice(head, end).replace(/\s+/g, ' ').trim()
  return (head ? '…' : '') + s + (end < text.length ? '…' : '')
}

function base(p: string) {
  return p.split('/').pop()
}

interface ResultItem {
  key: string
  title: string
  subtitle?: string
  snippet?: string | null
  action: () => void
}

const planResults = computed<ResultItem[]>(() => {
  const q = settled.value.toLowerCase()
  if (!q) return []
  const out: ResultItem[] = []
  for (const g of plans.groups) {
    for (const p of g.plans) {
      const name = base(p.path) ?? ''
      const nameHit =
        name.toLowerCase().includes(q) ||
        planDisplayName(p.path).toLowerCase().includes(q)
      const content = plans.contents.get(p.name)
      const snip = content ? snippetAround(content, q) : null
      if (!nameHit && !snip) continue
      out.push({
        key: p.path,
        title: name,
        subtitle: `${g.label} · ${formatDateTime(p.modified)}`,
        snippet: snip,
        action: () => void plans.open(p),
      })
    }
  }
  return out
})

const projectResults = computed<ResultItem[]>(() => {
  const q = settled.value.toLowerCase()
  if (!q) return []
  const out: ResultItem[] = []
  for (const p of tree.projects) {
    const pHit = p.name.toLowerCase().includes(q)
    const cHits = p.checkouts
      .filter((c) => c.name.toLowerCase().includes(q))
      .map((c) => c.name)
    if (!pHit && !cHits.length) continue
    out.push({
      key: `p:${p.name}`,
      title: p.name,
      subtitle: cHits.length
        ? `checkout${cHits.length > 1 ? 's' : ''}: ${cHits.join(', ')}`
        : p.path,
      action: () => {
        ui.drawer = 'projects'
      },
    })
  }
  return out
})

async function openConv(ref: string) {
  try {
    await convs.resume(ref)
    // A deliberate pick while an agent chat holds the stage hands it
    // back to the secretary; in drawer mode the column stays open.
    if (settings.agentChatStage) agentChats.activateSecretary()
    if (!isDesktop()) emit('close')
  } catch (e) {
    ui.toast(`Resume failed: ${e}`, 'error')
  }
}

const convResults = computed<ResultItem[]>(() => {
  const q = settled.value.toLowerCase()
  if (!q) return []
  const deep = new Map(convDeep.value.map((d) => [d.ref, d]))
  const seen = new Set<string>()
  const out: ResultItem[] = []
  for (const c of convs.items) {
    const hit =
      (c.title ?? '').toLowerCase().includes(q) ||
      c.ref.toLowerCase().includes(q)
    const d = deep.get(c.ref)
    if (!hit && !d) continue
    seen.add(c.ref)
    out.push({
      key: c.ref,
      title: c.title || 'untitled',
      subtitle: `${c.ref} · ${c.msg_count} msgs`,
      snippet: d?.hits[0]?.snippet ?? null,
      action: () => void openConv(c.ref),
    })
  }
  for (const d of convDeep.value) {
    if (seen.has(d.ref)) continue
    out.push({
      key: d.ref,
      title: d.title || d.ref,
      subtitle: d.ref,
      snippet: d.hits[0]?.snippet ?? null,
      action: () => void openConv(d.ref),
    })
  }
  return out
})

function openAgent(s: AgentChatRef) {
  // The chat stacks as a column beside the drawer on desktop; below
  // sm the drawer collapses to reveal it — same as the other drawers.
  if (agentChats.toggleChat(s) && !isDesktop()) emit('close')
}

const agentResults = computed<ResultItem[]>(() => {
  const q = settled.value.toLowerCase()
  if (!q) return []
  const deep = new Map(agentDeep.value.map((d) => [d.blue_id, d]))
  const seen = new Set<string>()
  const out: ResultItem[] = []
  for (const s of agents.items) {
    const name = agentTitle(s)
    const hit =
      name.toLowerCase().includes(q) || s.blue_id.toLowerCase().includes(q)
    const d = deep.get(s.blue_id)
    if (!hit && !d) continue
    seen.add(s.blue_id)
    out.push({
      key: s.blue_id,
      title: name,
      subtitle: `${s.agent}${s.model ? ` (${s.model})` : ''} · ${s.project} · ${s.state}`,
      snippet: d?.hits[0]?.snippet ?? null,
      action: () =>
        openAgent({
          blue_id: s.blue_id,
          agent: s.agent,
          name: s.name,
          title: s.title,
          plan_path: s.plan_path,
          project: s.project,
          conversation: s.conversation,
          model: s.model,
        }),
    })
  }
  for (const d of agentDeep.value) {
    if (seen.has(d.blue_id)) continue
    out.push({
      key: d.blue_id,
      title: agentTitle(d),
      subtitle:
        `${d.agent ?? 'agent'} · ${d.project ?? ''} · ${d.blue_id}`.replace(
          ' ·  · ',
          ' · '
        ),
      snippet: d.hits[0]?.snippet ?? null,
      action: () =>
        openAgent({
          blue_id: d.blue_id,
          agent: d.agent,
          name: d.name,
          title: d.title,
          plan_path: d.plan_path,
          project: d.project,
        }),
    })
  }
  return out
})

function agentTitle(s: {
  plan_path?: string | null
  name?: string | null
  title?: string | null
  blue_id: string
}) {
  if (s.plan_path) return planDisplayName(s.plan_path)
  return s.name || s.title || s.blue_id
}

const groups = computed(() => [
  { key: 'plans', label: 'Plans', icon: FileText, items: planResults.value },
  {
    key: 'projects',
    label: 'Projects',
    icon: FolderGit2,
    items: projectResults.value,
  },
  {
    key: 'conversations',
    label: 'Conversations',
    icon: MessagesSquare,
    items: convResults.value,
  },
  {
    key: 'agents',
    label: 'Agent sessions',
    icon: Bot,
    items: agentResults.value,
  },
])

onMounted(() => {
  // Names refresh on open — the tree call also probes checkout names.
  void plans.refresh()
  void tree.refresh()
  void convs.refresh()
  void agents.refresh()
  input.value?.focus()
})
</script>

<template>
  <DrawerShell
    title="Search"
    resize-key="search"
    @close="emit('close')"
  >
    <div class="border-b border-zinc-800 px-3 py-2">
      <div class="relative">
        <Search
          class="pointer-events-none absolute left-2 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-zinc-500"
        />
        <input
          ref="input"
          v-model="query"
          placeholder="Search plans, projects, conversations, agents…"
          class="w-full rounded-md border border-zinc-800 bg-zinc-950 py-1.5 pl-7 pr-2 text-xs text-zinc-200 outline-none placeholder:text-zinc-600 focus:border-sky-500/50"
          @keydown.esc.stop="emit('close')"
        />
      </div>
      <div class="mt-1.5 flex items-center gap-1.5">
        <span class="text-[10px] uppercase tracking-wider text-zinc-600"
          >also inside</span
        >
        <button
          class="rounded-full px-2 py-0.5 text-[10px] transition-colors"
          :class="
            settings.searchDeepConversations
              ? 'bg-sky-500/20 text-sky-300'
              : 'bg-zinc-800/60 text-zinc-500 hover:text-zinc-300'
          "
          title="Secretary messages — grep every conversation's message bodies on the server (slow)"
          @click="
            settings.searchDeepConversations =
              !settings.searchDeepConversations
          "
        >
          messages
        </button>
        <button
          class="rounded-full px-2 py-0.5 text-[10px] transition-colors"
          :class="
            settings.searchDeepAgents
              ? 'bg-sky-500/20 text-sky-300'
              : 'bg-zinc-800/60 text-zinc-500 hover:text-zinc-300'
          "
          title="Agent chats — grep every session journal on the sidecar (slow)"
          @click="settings.searchDeepAgents = !settings.searchDeepAgents"
        >
          agent chats
        </button>
        <span v-if="deepLoading" class="ml-auto text-[10px] text-zinc-600"
          >searching…</span
        >
      </div>
    </div>

    <div
      v-if="!settled"
      class="px-3 py-6 text-center text-xs text-zinc-600"
    >
      Type to search names, plan bodies and more.
    </div>
    <template v-else>
      <template v-for="g in groups" :key="g.key">
        <div v-if="g.items.length">
          <div
            class="flex items-center gap-1.5 px-3 pb-1 pt-3 text-[10px] font-medium uppercase tracking-wider text-zinc-500"
          >
            <component :is="g.icon" class="h-3 w-3" />
            {{ g.label }}
          </div>
          <ul>
            <li
              v-for="r in g.items"
              :key="r.key"
              class="cursor-pointer border-b border-zinc-800/60 px-3 py-2 hover:bg-zinc-800/50"
              @click="r.action"
            >
              <div class="min-w-0 truncate text-sm text-zinc-200">
                {{ r.title }}
              </div>
              <div class="mt-0.5 truncate text-[10px] text-zinc-500">
                {{ r.subtitle }}
              </div>
              <div
                v-if="r.snippet"
                class="mt-0.5 text-[11px] leading-snug text-zinc-400"
              >
                {{ r.snippet }}
              </div>
            </li>
          </ul>
        </div>
      </template>
      <div
        v-if="!groups.some((g) => g.items.length)"
        class="px-3 py-6 text-center text-xs text-zinc-600"
      >
        No results.
      </div>
    </template>
  </DrawerShell>
</template>
