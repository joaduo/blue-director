<script setup lang="ts">
import { computed, ref } from 'vue'
import { CheckCheck, GitMerge, LoaderCircle, X } from 'lucide-vue-next'
import { useAgentsStore } from '../../stores/agents'
import { usePlanQueuesStore } from '../../stores/planQueues'
import { storage, storageKeys } from '../../services/storage'
import { MERGE_OFFER_TTL_MS } from '../../stores/chat'
import type { AgentChat } from '../../stores/agentChats'

/** Inline merge card at the end of an agent chat's history — the
 * persistent surface of the finish toast's "Merge to main" action.
 * Shows while the session is done successfully and its checkout is
 * not yet merged; two-step confirm like CheckoutActionsMenu (first
 * click arms red, second dispatches). After dispatch — or once a
 * plan-queue re-probe flags the entry `merged` — the card flips to
 * a merged marker. */
const props = defineProps<{ chat: AgentChat }>()

const agents = useAgentsStore()
const planQueues = usePlanQueuesStore()

const session = computed(
  () =>
    agents.items.find((s) => s.blue_id === props.chat.blueId) ?? null
)

/** The queue entry this session ran under, when the plan queue knows
 * it — its `merged` flag is the re-probed truth for the card. */
const queueEntry = computed(() =>
  planQueues.entryForSession(props.chat.blueId, session.value?.dispatch_id)
)

const armed = ref(false)
const merging = ref(false)
const merged = ref(false)

/** Client-side dismiss, persisted per session — a stale offer stays
 * gone across reloads. */
const dismissKey = computed(() =>
  storageKeys.mergeDismissed(props.chat.blueId)
)
const dismissed = ref(storage.get(dismissKey.value) === '1')
function dismiss() {
  dismissed.value = true
  storage.set(dismissKey.value, '1')
}

/** The offer expires like the stored merge_offer records (the session's
 * last activity is the closest timestamp it has). */
const expired = computed(() => {
  const last = session.value?.last_activity
  return last != null && Date.now() - last * 1000 > MERGE_OFFER_TTL_MS
})

const mergedAlready = computed(
  () => merged.value || queueEntry.value?.merged === true
)

/** Done successfully only — a busy/failed/interrupted session 409s
 * anyway, but the card only belongs on a clean finish. */
const mergeable = computed(
  () =>
    session.value?.done === true &&
    session.value?.state === 'idle' &&
    !mergedAlready.value
)

const checkoutLabel = computed(
  () => queueEntry.value?.checkout ?? 'session checkout'
)

async function merge() {
  if (!armed.value) {
    armed.value = true
    return
  }
  armed.value = false
  if (merging.value) return
  merging.value = true
  try {
    if (await agents.mergeSession(props.chat.blueId)) {
      merged.value = true
      void planQueues.refresh()
    }
  } finally {
    merging.value = false
  }
}
</script>

<template>
  <div
    v-if="(mergeable || mergedAlready) && !dismissed && !expired"
    data-testid="agent-merge-card"
    class="mx-3 mb-2 flex shrink-0 items-center gap-2 rounded-md border px-3 py-2 text-xs"
    :class="
      mergedAlready
        ? 'border-emerald-800/60 bg-emerald-950/30 text-emerald-300'
        : 'border-zinc-800 bg-zinc-900/80 text-zinc-300'
    "
  >
    <template v-if="mergedAlready">
      <CheckCheck class="h-3.5 w-3.5 shrink-0" />
      <span class="min-w-0 flex-1 truncate">{{ checkoutLabel }} merged to main</span>
      <button
        class="shrink-0 rounded p-0.5 text-zinc-500 transition-colors hover:bg-zinc-800 hover:text-zinc-300"
        title="Dismiss — hides this merge card for the session"
        @click="dismiss"
      >
        <X class="h-3 w-3" />
      </button>
    </template>
    <template v-else>
      <GitMerge class="h-3.5 w-3.5 shrink-0 text-zinc-400" />
      <span class="min-w-0 flex-1 truncate">
        Agent finished — merge {{ checkoutLabel }} to main?
      </span>
      <button
        class="flex shrink-0 items-center gap-1.5 rounded border px-2 py-1 transition-colors hover:bg-zinc-800 disabled:opacity-40"
        :class="
          armed
            ? 'border-red-500/50 text-red-300'
            : 'border-zinc-700 text-sky-300'
        "
        :disabled="merging"
        :title="
          armed
            ? 'Confirm merge — merges this session’s checkout branch into the principal repo’s default branch'
            : 'Merge to main — merges this session’s checkout branch into the principal repo’s default branch'
        "
        @click="merge"
      >
        <LoaderCircle v-if="merging" class="h-3 w-3 animate-spin" />
        {{ armed ? 'Confirm merge' : 'Merge to main' }}
      </button>
      <button
        class="shrink-0 rounded p-0.5 text-zinc-500 transition-colors hover:bg-zinc-800 hover:text-zinc-300"
        title="Dismiss — hides this merge card for the session"
        @click="dismiss"
      >
        <X class="h-3 w-3" />
      </button>
    </template>
  </div>
</template>
