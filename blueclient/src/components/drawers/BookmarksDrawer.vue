<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import {
  Bot,
  Globe,
  MessagesSquare,
  Pencil,
  Pin,
  PinOff,
  Search,
  StickyNote,
  Trash2,
  User,
} from 'lucide-vue-next'
import DrawerShell from '../ui/DrawerShell.vue'
import IconButton from '../ui/IconButton.vue'
import SearchRow from '../ui/SearchRow.vue'
import SortMenu from '../ui/SortMenu.vue'
import { formatDateTime } from '../../utils/format'
import { useBookmarksStore } from '../../stores/bookmarks'
import type { Bookmark } from '../../services/api'
import { useChatStore } from '../../stores/chat'
import { useSettingsStore } from '../../stores/settings'

/** `floating` renders the shell as an overlay above the docked
 * drawers (desktop) instead of a column — App.vue mounts it outside
 * the `ui.drawer` chain then. Below `sm` both slots overlay the same
 * way; the pin flag only reshapes desktop. */
defineProps<{ floating?: boolean }>()
const emit = defineEmits<{ close: [] }>()

const bookmarks = useBookmarksStore()
const chat = useChatStore()
const settings = useSettingsStore()

const searchOpen = ref(false)
const query = ref('')
/** What the server actually greps — the query debounced. */
const settled = ref('')
let debounce: ReturnType<typeof setTimeout> | null = null

watch(query, (v) => {
  if (debounce) clearTimeout(debounce)
  debounce = setTimeout(() => {
    settled.value = v.trim()
  }, 250)
})

/** Natural direction per criterion (date newest-first); a user pick
 * persists in `bookmarkSortDir` and applies to whichever criterion
 * is selected — the convSort convention. */
const effectiveOrder = computed<'asc' | 'desc'>(
  () =>
    settings.bookmarkSortDir ??
    (settings.bookmarkSort === 'date' ? 'desc' : 'asc')
)

const sortOptions = [
  { value: 'date', label: 'Bookmarked', tip: 'When the bubble was saved' },
  {
    value: 'conversation',
    label: 'Conversation',
    tip: 'Conversation title, alphabetical',
  },
  { value: 'text', label: 'Text', tip: 'Bubble text, alphabetical' },
] as const

const sortDirection = computed(() => ({
  ascending: effectiveOrder.value === 'asc',
  onToggle: () => {
    settings.bookmarkSortDir = effectiveOrder.value === 'asc' ? 'desc' : 'asc'
  },
}))

/** Scope ref — `null` lists every conversation's bookmarks. */
const scopeRef = computed(() =>
  settings.bookmarkScope === 'conversation' ? chat.conversationRef : null
)

function fetchList() {
  void bookmarks.refresh({
    q: settled.value,
    sort: settings.bookmarkSort,
    order: effectiveOrder.value,
    ref: scopeRef.value,
  })
}

watch(
  [
    settled,
    () => settings.bookmarkSort,
    () => settings.bookmarkSortDir,
    scopeRef,
    // A bus-side mutation (this or another client) re-pulls the list.
    () => bookmarks.version,
  ],
  fetchList
)

onMounted(fetchList)

function toggleSearch() {
  searchOpen.value = !searchOpen.value
  if (!searchOpen.value) query.value = ''
}

// -- per-row state ---------------------------------------------------------

/** Two-step delete — the armed icon's next click executes. */
const confirming = ref<string | null>(null)
let confirmTimer: ReturnType<typeof setTimeout> | null = null

function confirmRemove(b: Bookmark) {
  if (confirming.value === b.id) {
    confirming.value = null
    void bookmarks.remove(b)
    return
  }
  confirming.value = b.id
  if (confirmTimer) clearTimeout(confirmTimer)
  confirmTimer = setTimeout(() => (confirming.value = null), 3000)
}

const editingId = ref<string | null>(null)
const noteText = ref('')

function startNote(b: Bookmark) {
  editingId.value = b.id
  noteText.value = b.note ?? ''
}

function saveNote(b: Bookmark) {
  void bookmarks.saveNote(b, noteText.value)
  editingId.value = null
}
</script>

<template>
  <DrawerShell
    title="Bookmarks"
    resize-key="bookmarks"
    :floating="floating"
    @close="emit('close')"
  >
    <template #actions>
      <IconButton
        :tip="
          settings.bookmarksPinned
            ? 'Pinned — docked as a column; unpin to float it above the other drawers'
            : 'Floating — stays above the other drawers and hides after a jump; pin to dock it'
        "
        :active="settings.bookmarksPinned"
        class="hidden sm:block"
        @click="settings.bookmarksPinned = !settings.bookmarksPinned"
      >
        <component
          :is="settings.bookmarksPinned ? Pin : PinOff"
          class="h-4 w-4"
        />
      </IconButton>
      <IconButton
        :tip="
          settings.bookmarkScope === 'all'
            ? 'Scope: every conversation — click to show only the one on stage'
            : 'Scope: the conversation on stage — click to show every conversation'
        "
        :active="settings.bookmarkScope === 'conversation'"
        @click="
          settings.bookmarkScope =
            settings.bookmarkScope === 'all' ? 'conversation' : 'all'
        "
      >
        <component
          :is="settings.bookmarkScope === 'all' ? Globe : MessagesSquare"
          class="h-4 w-4"
        />
      </IconButton>
      <SortMenu
        tip="Sort bookmarks — ordering criterion and direction"
        :options="sortOptions"
        :current="settings.bookmarkSort"
        :direction="sortDirection"
        @select="
          (v) => (settings.bookmarkSort = v as typeof settings.bookmarkSort)
        "
      />
      <IconButton
        tip="Search bookmarks — grep bubble text, prompting question, notes and titles"
        :active="searchOpen"
        @click="toggleSearch"
      >
        <Search class="h-4 w-4" />
      </IconButton>
    </template>

    <SearchRow
      v-if="searchOpen"
      v-model="query"
      placeholder="Search bookmarked messages…"
      @close="toggleSearch"
    />
    <div
      v-if="scopeRef"
      class="border-b border-zinc-800 px-3 py-1.5 text-[10px] uppercase tracking-wider text-zinc-600"
    >
      {{ scopeRef }}
    </div>

    <ul>
      <li
        v-for="b in bookmarks.items"
        :key="b.id"
        class="group cursor-pointer border-b border-zinc-800/60 px-3 py-2 hover:bg-zinc-800/50"
        :class="b.dead && 'opacity-60'"
        :title="
          b.dead
            ? 'The bookmarked message is gone — its conversation or the message itself was deleted'
            : 'Jump to the message'
        "
        @click="bookmarks.jump(b)"
      >
        <div class="flex min-w-0 items-center gap-1.5">
          <component
            :is="b.role === 'user' ? User : Bot"
            class="h-3 w-3 shrink-0 text-zinc-500"
          />
          <span class="min-w-0 truncate text-sm text-zinc-200">{{
            b.title || b.ref
          }}</span>
          <span
            v-if="b.dead"
            class="shrink-0 rounded bg-red-500/10 px-1 py-px text-[9px] uppercase tracking-wide text-red-400"
            >gone</span
          >
          <span
            class="ml-auto flex shrink-0 items-center gap-0.5 reveal-on-hover"
            @click.stop
          >
            <IconButton
              tip="Edit the note"
              :active="editingId === b.id"
              @click="startNote(b)"
            >
              <Pencil class="h-3.5 w-3.5" />
            </IconButton>
            <IconButton
              :tip="
                confirming === b.id
                  ? 'Click again to delete the bookmark'
                  : 'Delete this bookmark'
              "
              :armed="confirming === b.id"
              @click="confirmRemove(b)"
            >
              <Trash2
                class="h-3.5 w-3.5"
                :class="confirming === b.id && 'text-red-400'"
              />
            </IconButton>
          </span>
        </div>
        <div class="mt-0.5 truncate text-[10px] text-zinc-500">
          {{ b.ref }} · {{ formatDateTime(b.created_at) }}
        </div>
        <div
          v-if="b.context"
          class="mt-0.5 truncate text-[11px] italic text-zinc-500"
          :title="`Prompted by: ${b.context}`"
        >
          ↩ {{ b.context }}
        </div>
        <div class="mt-0.5 text-[11px] leading-snug text-zinc-400">
          {{ b.snippet }}
        </div>
        <div v-if="editingId === b.id" class="mt-1" @click.stop>
          <input
            v-model="noteText"
            placeholder="Note…"
            class="w-full rounded-md border border-zinc-700 bg-zinc-950 px-2 py-1 text-xs text-zinc-200 outline-none placeholder:text-zinc-600 focus:border-sky-600"
            @keydown.enter="saveNote(b)"
            @keydown.esc.stop="editingId = null"
          />
        </div>
        <div
          v-else-if="b.note"
          class="mt-0.5 flex items-start gap-1 text-[11px] text-amber-300/80"
        >
          <StickyNote class="mt-0.5 h-3 w-3 shrink-0" />
          <span class="min-w-0">{{ b.note }}</span>
        </div>
      </li>
      <li
        v-if="!bookmarks.items.length && !bookmarks.loading"
        class="px-3 py-6 text-center text-xs text-zinc-600"
      >
        {{
          settled
            ? 'No bookmarks match the search.'
            : scopeRef
              ? 'No bookmarks in this conversation.'
              : 'No bookmarks yet — hover a message bubble and click the bookmark icon.'
        }}
      </li>
      <li
        v-if="bookmarks.loading"
        class="px-3 py-2 text-[10px] text-zinc-600"
      >
        loading…
      </li>
    </ul>
  </DrawerShell>
</template>
