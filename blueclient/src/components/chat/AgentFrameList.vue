<script setup lang="ts">
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import {
  AtSign,
  Bookmark,
  Brain,
  ChevronRight,
  Clock,
  Folder,
  GitFork,
  Globe,
  Mic,
  Square,
  Terminal,
  Volume2,
  VolumeX,
} from 'lucide-vue-next'
import AgentToolRow from './AgentToolRow.vue'
import { formatTime } from '../../utils/format'
import IconButton from '../ui/IconButton.vue'
import ChatSearchBar from '../ui/ChatSearchBar.vue'
import HighlightText from '../ui/HighlightText.vue'
import {
  collapseDetailRuns,
  groupAgentFrames,
  withMergeOffers,
  withSecretaryRecords,
} from './agentItems'
import type { AgentItem } from './agentItems'
import MergeOfferBubble from './MergeOfferBubble.vue'
import { useSpeech } from '../../composables/useSpeech'
import { useTextSearch } from '../../composables/useTextSearch'
import {
  mentionLabel,
  type AgentFrame,
  type BusEvent,
  type MergeOfferEntry,
  type QueuedPrompt,
} from '../../types'

/** Presentational journal-frame list — shared by the agent chat view
 * and the secretary stage's detailed mode. The parent owns fetching;
 * `onLoadOlder` is invoked when the scroller nears the top. */
const props = withDefaults(
  defineProps<{
    frames: AgentFrame[]
    hasMore: boolean
    loadingOlder: boolean
    ready: boolean
    /** Stable console identity (chat ref / blue_id) — namespaces the
     * per-bubble speak ids so two open consoles never collide. */
    chatRef?: string
    emptyText?: string
    /** In-conversation find bar — the parent header toggles it. */
    search?: boolean
    /** Stored merge offers to interleave at their event timestamps
     * (secretary journal view only — agent session journals have none). */
    offers?: MergeOfferEntry[]
    /** Stored secretary records (notices, event notes, tool calls) to
     * interleave at their event timestamps — secretary stage only. */
    records?: BusEvent[]
    /** Prompts waiting in this conversation's server-side queue —
     * rendered as dashed user rows after the settled items. */
    queued?: QueuedPrompt[]
    /** Text of the agent message the speech pipeline is currently
     * reading (small-id chat bubbles don't map onto journal seqs —
     * the parent matches by text). */
    speakingText?: string | null
    /** Journal frames carry no detected language — the parent can
     * resolve one per text (secretary stage matches the chat store's
     * agent bubbles) so the speak button picks the mapped voice. */
    langFor?: (text: string) => string | undefined
    /** eventId → bookmarked — enables the per-bubble bookmark toggle
     * (undefined hides it: sidecar-journal rows have no stored bus
     * event to anchor on). */
    bookmarked?: (eventId: number) => boolean
    /** Show the per-bubble fork/quote action on rows carrying a
     * stored event id (secretary stage only). */
    forkable?: boolean
    /** A `data-search-key` row to scroll to + flash once — the
     * bookmark deep-link target. */
    anchor?: string | null
    onLoadOlder?: () => void | Promise<void>
  }>(),
  {
    chatRef: '',
    emptyText: 'No journal events yet.',
    search: false,
    offers: () => [],
    records: () => [],
    queued: () => [],
    speakingText: null,
    anchor: null,
  }
)
const emit = defineEmits<{
  closeSearch: []
  toggleBookmark: [eventId: number]
  anchorConsumed: []
  /** Fork/quote picker request — the bubble's stored event id + the
   * click for card placement. */
  fork: [eventId: number, ev: MouseEvent]
}>()

const scroller = ref<HTMLElement | null>(null)
const nearBottom = ref(true)
const expandedThoughts = ref<Set<string>>(new Set())
/** The three view states of a collapsible detail group — the chevron
 * rotates with openness: 0° collapsed, 45° tail, 90° expanded. */
type GroupView = 'collapsed' | 'tail' | 'expanded'
/** Members a `tail` group keeps on screen — older ones hide behind a
 * "… N earlier" marker so a streaming run cannot grow the journal
 * downward. */
const TAIL_LEN = 5
/** Per-group state override — untouched groups ride the live tail:
 * the last item while a turn streams shows in tail mode, folding to
 * collapsed once a bubble or a turn-terminal row lands behind it.
 * The user's pick persists for the section for the conversation. */
const groupOverride = ref(new Map<string, GroupView>())
const speech = useSpeech()

const items = computed(() =>
  collapseDetailRuns(
    withSecretaryRecords(
      withMergeOffers(groupAgentFrames(props.frames), props.offers),
      props.records
    )
  )
)

type GroupItem = Extract<AgentItem, { t: 'group' }>

/** Marker row a tailed group emits above its visible tail — "… N
 * earlier"; clicking it expands the whole run. */
type TailMarker = {
  t: 'tail'
  key: string
  hidden: number
  group: GroupItem
}

function groupState(item: GroupItem): GroupView {
  const o = groupOverride.value.get(item.key)
  if (o) return o
  return items.value[items.value.length - 1] === item
    ? 'tail'
    : 'collapsed'
}

/** collapsed → tail → expanded → collapsed: each click reveals more,
 * matching the chevron's 0°/45°/90° rotation. */
const GROUP_NEXT: Record<GroupView, GroupView> = {
  collapsed: 'tail',
  tail: 'expanded',
  expanded: 'collapsed',
}

function toggleGroup(item: GroupItem) {
  groupOverride.value.set(item.key, GROUP_NEXT[groupState(item)])
}

/** A search hit or a click on the "… N earlier" marker opens the
 * whole run. */
function expandGroup(item: GroupItem) {
  groupOverride.value.set(item.key, 'expanded')
}

function groupTip(item: GroupItem): string {
  const state = groupState(item)
  const mode =
    state === 'tail'
      ? `last ${Math.min(TAIL_LEN, item.items.length)} shown`
      : state === 'expanded'
        ? 'all shown'
        : 'collapsed'
  const next =
    state === 'collapsed'
      ? 'show the last 5'
      : state === 'tail'
        ? 'show all'
        : 'collapse'
  return `${item.items.length} work details — ${mode} — click to ${next}`
}

/** The rendered row list: each group contributes its chip/header row,
 * plus its member rows when expanded — or a "… N earlier" marker and
 * the last `TAIL_LEN` members in tail mode. Members render through
 * the same templates as top-level rows, so keys (thought expansion,
 * search anchors) stay identical. */
const renderRows = computed<(AgentItem | TailMarker)[]>(() => {
  const out: (AgentItem | TailMarker)[] = []
  for (const item of items.value) {
    out.push(item)
    if (item.t !== 'group') continue
    const state = groupState(item)
    if (state === 'expanded') {
      out.push(...item.items)
    } else if (state === 'tail') {
      const hidden = item.items.length - TAIL_LEN
      if (hidden > 0)
        out.push({
          t: 'tail',
          key: `${item.key}:tail`,
          hidden,
          group: item,
        })
      out.push(...item.items.slice(-TAIL_LEN))
    }
  }
  return out
})

/** member row key -> its group key — used to auto-expand a collapsed
 * group when a search hit lands inside it. */
const memberGroup = computed(() => {
  const m = new Map<string, GroupItem>()
  for (const i of items.value)
    if (i.t === 'group') for (const sub of i.items) m.set(sub.key, i)
  return m
})

/** Keys of rows rendered inside an expanded group — they get a deeper
 * left indent (double the chip's `ml-2`) so membership reads visually. */
const nestedKeys = computed(() => new Set(memberGroup.value.keys()))

/** Margin classes for a detail row: group members indent one extra
 * `ml-2` step under the chip; top-level rows use the bubble gutters. */
const rowMargin = (key: string) =>
  nestedKeys.value.has(key) ? 'ml-4 mr-2' : 'mx-2'

/** Total elapsed of a grouped run, first→last member, as a clock
 * duration (`m:ss`, or `h:mm:ss` at/past an hour). */
function fmtDuration(seconds: number) {
  const s = Math.max(0, Math.round(seconds))
  const h = Math.floor(s / 3600)
  const m = Math.floor((s % 3600) / 60)
  const pad = (n: number) => String(n).padStart(2, '0')
  return h > 0
    ? `${h}:${pad(m)}:${pad(s % 60)}`
    : `${m}:${pad(s % 60)}`
}

const groupElapsed = (item: GroupItem) =>
  fmtDuration(item.items[item.items.length - 1].ts - item.items[0].ts)

const {
  query: searchQuery,
  index: searchIndex,
  hits: searchHits,
  active: activeHit,
  next: searchNext,
  prev: searchPrev,
  open: searchOpen,
  close: searchClose,
} = useTextSearch(
  () =>
    items.value
      .flatMap((i) => (i.t === 'group' ? i.items : [i]))
      .filter(
        (i) =>
          i.t === 'user' ||
          i.t === 'assistant' ||
          i.t === 'thought' ||
          i.t === 'system'
      )
      .map((i) => ({ key: i.key, text: i.text })),
  (key) => {
    const group = memberGroup.value.get(key)
    if (group) expandGroup(group)
    void nextTick(() => {
      scroller.value
        ?.querySelector(`[data-search-key="${key}"]`)
        ?.scrollIntoView({ block: 'center', behavior: 'smooth' })
    })
  }
)

watch(
  () => props.search,
  (v) => (v ? searchOpen() : searchClose())
)

/** Bookmark deep-link: scroll the named row (`u<eventId>` /
 * `a<eventId>` — bookmarkable rows are never folded into detail
 * groups) to center and flash it briefly. `immediate` covers a jump
 * that landed before a remount. */
const flashKey = ref<string | null>(null)
let flashTimer: ReturnType<typeof setTimeout> | null = null
watch(
  () => props.anchor,
  async (key) => {
    if (!key) return
    await nextTick()
    const el = scroller.value?.querySelector(`[data-search-key="${key}"]`)
    if (el) {
      el.scrollIntoView({ block: 'center', behavior: 'smooth' })
      flashKey.value = key
      if (flashTimer) clearTimeout(flashTimer)
      flashTimer = setTimeout(() => {
        if (flashKey.value === key) flashKey.value = null
      }, 2200)
    }
    emit('anchorConsumed')
  },
  { immediate: true }
)

/** Char offset of the focused hit inside a row, null elsewhere. */
function hitStart(key: string): number | null {
  return activeHit.value?.key === key ? activeHit.value.start : null
}

/** `speakingId` is a single global number shared with the secretary
 * chat (small sequential ids) — agent bubbles live above 2^32 in a
 * per-console band derived from `chatRef`, so ids never collide.
 * The 1e6 seq stride keeps different hashes non-overlapping while a
 * journal stays under a million frames. */
function hash32(s: string): number {
  let h = 5381
  for (let i = 0; i < s.length; i++) h = ((h * 33) ^ s.charCodeAt(i)) >>> 0
  return h
}

const speakBase = computed(() => 2 ** 32 + hash32(props.chatRef) * 1e6)
// Row keys (not journal seqs) — seqs restart when a conversation's
// agent session rebinds, so seq-derived speak ids would collide.
const speakId = (key: string) => speakBase.value + (hash32(key) % 1e6)
const speaking = (key: string) => speech.speakingId.value === speakId(key)
/** The voice pipeline's auto-spoken bubble carries a small chat id —
 * the stage marks the assistant row whose text it is reading. The
 * stream text mutates as chunks land (trailing space, later sentences
 * of the same turn) so the frame's text is a prefix of it. */
const speakingText = (item: { t: string; key: string; text?: string }) =>
  speaking(item.key) ||
  (item.t === 'assistant' &&
    item.text != null &&
    item.text !== '' &&
    props.speakingText != null &&
    props.speakingText.startsWith(item.text))

function sourceIcon(source?: string) {
  switch (source) {
    case 'voice':
    case 'web-mic':
      return Mic
    case 'cli':
      return Terminal
    default:
      return Globe
  }
}

function toggleSpeak(key: string, text: string) {
  if (speaking(key)) speech.stop()
  else speech.speak(speakId(key), text, props.langFor?.(text))
}

/** Bubble bookmark toggle — only rows carrying a stored event id can
 * offer it (the guard also narrows `eventId` for the emit). */
function bookmarked(item: { eventId?: number }): boolean {
  return item.eventId != null && (props.bookmarked?.(item.eventId) ?? false)
}

function toggleBookmark(item: { eventId?: number }) {
  if (item.eventId != null) emit('toggleBookmark', item.eventId)
}

/** Fork/quote request — only rows carrying a stored event id can
 * anchor one (the guard also narrows `eventId` for the emit). */
function forkAt(item: { eventId?: number }, ev: MouseEvent) {
  if (item.eventId != null) emit('fork', item.eventId, ev)
}

const fmtTs = (ts: number) => formatTime(ts * 1000)

function toggleThought(key: string) {
  if (expandedThoughts.value.has(key)) {
    expandedThoughts.value.delete(key)
  } else {
    expandedThoughts.value.add(key)
  }
}

async function loadOlderPreserving() {
  const el = scroller.value
  if (!el || props.loadingOlder || !props.onLoadOlder) return
  const prevHeight = el.scrollHeight
  const prevTop = el.scrollTop
  await props.onLoadOlder()
  await nextTick()
  if (el) el.scrollTop = prevTop + (el.scrollHeight - prevHeight)
}

function onScroll() {
  const el = scroller.value
  if (!el) return
  nearBottom.value =
    el.scrollHeight - el.scrollTop - el.clientHeight < 80
  if (el.scrollTop < 80 && props.hasMore) {
    void loadOlderPreserving()
  }
}

function scrollToBottom() {
  const el = scroller.value
  if (!el) return
  nearBottom.value = true
  el.scrollTop = el.scrollHeight
}

// Always land on the last message when entering a chat — covers
// re-activating an already-loaded chat and switching between open
// chats (the view is keyed by ref, so this runs per chat).
onMounted(async () => {
  await nextTick()
  // An anchor pending at mount scrolls its own way — don't
  // bottom-jump over it.
  if (!props.anchor) scrollToBottom()
})

watch(
  () => [
    items.value.length,
    items.value[items.value.length - 1]?.key,
    items.value[items.value.length - 1]?.t === 'assistant'
      ? (items.value[items.value.length - 1] as { text?: string }).text
      : '',
  ],
  async () => {
    if (!nearBottom.value) return
    await nextTick()
    scroller.value?.scrollTo({ top: scroller.value.scrollHeight })
  }
)
</script>

<template>
  <div class="flex min-h-0 flex-1 flex-col">
    <ChatSearchBar
      v-if="props.search"
      v-model="searchQuery"
      :index="searchIndex"
      :count="searchHits.length"
      @next="searchNext"
      @prev="searchPrev"
      @close="emit('closeSearch')"
    />
    <div
      ref="scroller"
      class="flex-1 overflow-y-auto px-0 py-4"
      @scroll.passive="onScroll"
    >
      <div class="flex flex-col gap-2">
      <div
        v-if="loadingOlder"
        class="self-center py-1 text-[10px] text-zinc-600"
      >
        loading older…
      </div>
      <div
        v-if="!items.length && !loadingOlder"
        class="self-center py-16 text-sm text-zinc-600"
      >
        {{ ready ? emptyText : 'Loading history…' }}
      </div>

      <template v-for="item in renderRows" :key="item.key">
        <!-- user -->
        <div
          v-if="item.t === 'user'"
          class="group flex justify-end"
          :data-search-key="item.key"
        >
          <div
            class="min-w-0 flex-1 rounded-xl bg-sky-950/70 px-3 py-2 text-sm leading-relaxed text-sky-50 ml-8 mr-2 transition-shadow"
            :class="flashKey === item.key && 'ring-2 ring-amber-400/80'"
          >
            <div
              v-if="item.source"
              class="mb-0.5 flex items-center gap-1 text-[10px] uppercase tracking-wide text-sky-300/60"
            >
              <component :is="sourceIcon(item.source)" class="h-3 w-3" />
              {{ item.source }}
            </div>
            <div
              v-if="item.mentions?.length"
              class="mb-1 flex flex-wrap gap-1"
            >
              <span
                v-for="(m, mi) in item.mentions"
                :key="mi"
                class="inline-flex items-center gap-1 rounded-md border border-sky-500/30 bg-sky-500/10 px-1.5 py-0.5 font-mono text-[10px] text-sky-300"
                :title="`Mentioned file — ${mentionLabel(m)}`"
              >
                <component
                  :is="m.path.endsWith('/') ? Folder : AtSign"
                  class="h-3 w-3 shrink-0"
                />
                {{ mentionLabel(m) }}
              </span>
            </div>
            <div class="whitespace-pre-wrap wrap-anywhere">
              <HighlightText
                :text="item.text"
                :query="searchQuery"
                :active-start="hitStart(item.key)"
              />
            </div>
            <div
              class="mt-1 flex items-center justify-between gap-2 text-[10px] text-sky-300/50"
            >
              <span class="flex gap-0.5">
                <span
                  v-if="props.bookmarked && item.eventId != null"
                  class="flex gap-0.5"
                  :class="bookmarked(item) ? '' : 'reveal-on-hover'"
                >
                  <IconButton
                    :tip="
                      bookmarked(item)
                        ? 'Remove the bookmark'
                        : 'Bookmark this message — saves it in the bookmarks drawer'
                    "
                    :active="bookmarked(item)"
                    @click="toggleBookmark(item)"
                  >
                    <Bookmark class="h-3.5 w-3.5" />
                  </IconButton>
                </span>
                <span
                  v-if="props.forkable && item.eventId != null"
                  class="flex gap-0.5 reveal-on-hover"
                >
                  <IconButton
                    tip="Fork / quote from here — start a new conversation seeded at this message"
                    @click="forkAt(item, $event)"
                  >
                    <GitFork class="h-3.5 w-3.5" />
                  </IconButton>
                </span>
              </span>
              <span>{{ fmtTs(item.ts) }}</span>
            </div>
          </div>
        </div>

        <!-- assistant -->
        <div
          v-else-if="item.t === 'assistant'"
          class="group flex justify-start"
          :data-search-key="item.key"
        >
          <div
            class="min-w-0 flex-1 rounded-xl bg-zinc-800/80 px-3 py-2 text-sm leading-relaxed text-zinc-100 ml-2 mr-8 transition-shadow"
            :class="flashKey === item.key && 'ring-2 ring-amber-400/80'"
          >
            <div class="whitespace-pre-wrap wrap-anywhere">
              <HighlightText
                :text="item.text"
                :query="searchQuery"
                :active-start="hitStart(item.key)"
              />
            </div>
            <div
              class="mt-1 flex items-center justify-between gap-2 text-[10px] text-zinc-500"
            >
              <span
                >{{ fmtTs(item.ts) }}
                <span
                  v-if="item.quiet"
                  class="ml-1 inline-flex items-center align-middle text-zinc-500"
                  title="Quiet message — text only, never spoken"
                  ><VolumeX class="h-3 w-3" /></span
              ></span>
              <span class="flex gap-0.5">
                <span
                  v-if="props.bookmarked && item.eventId != null"
                  class="flex gap-0.5"
                  :class="bookmarked(item) ? '' : 'reveal-on-hover'"
                >
                  <IconButton
                    :tip="
                      bookmarked(item)
                        ? 'Remove the bookmark'
                        : 'Bookmark this message — saves it in the bookmarks drawer'
                    "
                    :active="bookmarked(item)"
                    @click="toggleBookmark(item)"
                  >
                    <Bookmark class="h-3.5 w-3.5" />
                  </IconButton>
                </span>
                <span
                  v-if="props.forkable && item.eventId != null"
                  class="flex gap-0.5 reveal-on-hover"
                >
                  <IconButton
                    tip="Fork / quote from here — start a new conversation seeded at this message"
                    @click="forkAt(item, $event)"
                  >
                    <GitFork class="h-3.5 w-3.5" />
                  </IconButton>
                </span>
                <span class="flex gap-0.5 reveal-on-hover">
                  <IconButton
                    v-if="speech.supported"
                    :tip="
                      speakingText(item)
                        ? 'Stop speaking'
                        : 'Speak this message'
                    "
                    :active="speakingText(item)"
                    @click="toggleSpeak(item.key, item.text)"
                  >
                    <component
                      :is="speakingText(item) ? Square : Volume2"
                      class="h-3.5 w-3.5"
                    />
                  </IconButton>
                </span>
              </span>
            </div>
          </div>
        </div>

        <!-- thought -->
        <div
          v-else-if="item.t === 'thought'"
          class="self-start"
          :class="rowMargin(item.key)"
          :data-search-key="item.key"
        >
          <button
            class="flex items-center gap-1.5 rounded-md border border-zinc-800/60 bg-zinc-900/40 px-2 py-1 text-[11px] text-zinc-500 transition-colors hover:border-zinc-700 hover:text-zinc-400"
            :title="`Reasoning — ${item.text.length} chars`"
            @click="toggleThought(item.key)"
          >
            <ChevronRight
              class="h-3 w-3 transition-transform"
              :class="expandedThoughts.has(item.key) && 'rotate-90'"
            />
            <Brain class="h-3 w-3" />
            Thinking · {{ item.text.length }} chars
          </button>
          <div
            v-if="expandedThoughts.has(item.key)"
            class="mt-1 max-h-72 overflow-y-auto whitespace-pre-wrap wrap-anywhere rounded-md border border-zinc-800/60 bg-zinc-950/50 px-3 py-2 font-mono text-[11px] italic leading-relaxed text-zinc-500"
          >
            <HighlightText
              :text="item.text"
              :query="searchQuery"
              :active-start="hitStart(item.key)"
            />
          </div>
        </div>

        <!-- tool -->
        <AgentToolRow
          v-else-if="item.t === 'tool'"
          :item="item"
          :class="rowMargin(item.key)"
        />

        <!-- merge offer -->
        <MergeOfferBubble
          v-else-if="item.t === 'merge'"
          :offer="item.offer"
        />

        <!-- collapsed/tail/expanded work-detail group chip -->
        <div v-else-if="item.t === 'group'" class="mx-2 self-start">
          <button
            class="flex items-center gap-1.5 rounded-md border border-zinc-800 bg-zinc-900/60 px-2 py-1 text-[11px] text-zinc-500 transition-colors hover:border-zinc-700 hover:text-zinc-400"
            :title="groupTip(item)"
            @click="toggleGroup(item)"
          >
            <ChevronRight
              class="h-3 w-3 transition-transform"
              :class="
                groupState(item) === 'tail'
                  ? 'rotate-45'
                  : groupState(item) === 'expanded'
                    ? 'rotate-90'
                    : ''
              "
            />
            <span
              v-if="item.pending"
              class="h-1.5 w-1.5 animate-pulse rounded-full bg-amber-400"
            />
            <span class="font-mono">{{ item.letters }}</span>
            <span>· {{ item.items.length }} events</span>
            <span class="font-mono text-zinc-600">{{
              groupElapsed(item)
            }}</span>
          </button>
        </div>

        <!-- tail marker — earlier members hidden by a tailed group -->
        <button
          v-else-if="item.t === 'tail'"
          class="ml-4 mr-2 self-start rounded-md px-1.5 py-0.5 text-[10px] italic text-zinc-600 transition-colors hover:text-zinc-400"
          :title="`${item.hidden} earlier events hidden — click to expand the whole run`"
          @click="expandGroup(item.group)"
        >
          … {{ item.hidden }} earlier
        </button>

        <!-- system -->
        <div
          v-else
          class="self-center py-0.5 text-center text-[10px]"
          :data-search-key="item.key"
          :class="[
            rowMargin(item.key),
            item.tone === 'error'
              ? 'text-red-400'
              : item.tone === 'warn'
                ? 'text-amber-400/80'
                : 'text-zinc-600',
          ]"
        >
          <HighlightText
            :text="item.text"
            :query="searchQuery"
            :active-start="hitStart(item.key)"
          />
          · {{ fmtTs(item.ts) }}
        </div>
      </template>

      <!-- queued prompts — dashed user rows after the settled items -->
      <div
        v-for="q in props.queued"
        :key="`q${q.turn_id}`"
        class="flex justify-end"
      >
        <div
          class="min-w-0 flex-1 rounded-xl border border-dashed border-sky-500/40 bg-sky-950/70 px-3 py-2 text-sm leading-relaxed text-sky-50 opacity-60 ml-8 mr-2"
        >
          <div
            v-if="q.source"
            class="mb-0.5 flex items-center gap-1 text-[10px] uppercase tracking-wide text-sky-300/60"
          >
            <component :is="sourceIcon(q.source)" class="h-3 w-3" />
            {{ q.source }}
          </div>
          <div
            v-if="q.mentions?.length"
            class="mb-1 flex flex-wrap gap-1"
          >
            <span
              v-for="(m, mi) in q.mentions"
              :key="mi"
              class="inline-flex items-center gap-1 rounded-md border border-sky-500/30 bg-sky-500/10 px-1.5 py-0.5 font-mono text-[10px] text-sky-300"
              :title="`Mentioned file — ${mentionLabel(m)}`"
            >
              <component
                :is="m.path.endsWith('/') ? Folder : AtSign"
                class="h-3 w-3 shrink-0"
              />
              {{ mentionLabel(m) }}
            </span>
          </div>
          <div class="whitespace-pre-wrap wrap-anywhere">
            {{ q.text }}
          </div>
          <div
            class="mt-1 flex items-center justify-end text-[10px] text-sky-400/80"
          >
            <span
              class="inline-flex items-center gap-0.5 align-middle"
              title="Queued — sent when the running turn in this conversation finishes"
              ><Clock class="h-3 w-3"
            /></span>
          </div>
        </div>
      </div>
      </div>
    </div>
  </div>
</template>
