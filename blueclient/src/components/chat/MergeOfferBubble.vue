<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { CheckCheck, GitMerge, LoaderCircle, RotateCcw } from 'lucide-vue-next'
import { agent } from '../../services/api'
import { agentOpKey } from '../../stores/agents'
import { usePlanQueuesStore } from '../../stores/planQueues'
import { useUiStore } from '../../stores/ui'
import type { MergeOffer } from '../../types'

/** One stored `merge_offer` record — the inline merge-to-main bubble
 * a successful agent finish leaves in the secretary conversation.
 * Rendered by AgentFrameList (journal view, interleaved by
 * timestamp). Status
 * comes from `GET …/merge-status`, resolved on mount; Merge runs the
 * session merge endpoint and refusals land in `detail` as the
 * retryable error state. Two-step confirm like AgentMergeCard (first
 * click arms, second dispatches). */
const props = defineProps<{ offer: MergeOffer }>()

const planQueues = usePlanQueuesStore()
const ui = useUiStore()

const offer = computed(() => props.offer)
const armed = ref(false)
const merging = ref(false)

const label = computed(
  () =>
    offer.value?.checkoutName ||
    offer.value?.checkout ||
    'the session checkout'
)

const disabled = computed(() =>
  ['merged', 'gone', 'expired', 'unknown'].includes(
    offer.value?.status ?? 'unknown'
  )
)

async function merge() {
  const o = offer.value
  if (!o) return
  if (!armed.value) {
    armed.value = true
    return
  }
  armed.value = false
  if (merging.value) return
  merging.value = true
  try {
    const res = await ui.track(agent.agentMergeSession(o.blueId), {
      pending: `Merging ${label.value} to main…`,
      ok: `${label.value} merged to main`,
      title: `Merge ${o.blueId}`,
      key: agentOpKey(o.blueId),
      refs: { blueId: o.blueId },
      onError: (m) => {
        o.status = 'error'
        o.detail = m
      },
    })
    if (res === undefined) return
    o.status = 'merged'
    o.detail = null
    void planQueues.refresh()
  } finally {
    merging.value = false
  }
}

/** Resolve the live status via the merge-status endpoint — one call
 * per bubble on mount. A failed check leaves the bubble pending: its
 * Merge click still reaches the real gate (the POST refuses with the
 * reason), so the offer stays retryable instead of silently dead. */
async function resolve() {
  const o = offer.value
  if (!o.blueId) return
  try {
    const res = await agent.agentMergeStatus(o.blueId, o.offerId)
    o.status = res.status
    o.detail = res.detail ?? null
  } catch {
    o.detail = 'status check failed'
  }
}

onMounted(() => void resolve())

/** Error retry — re-derives the live status (a cleared refusal flips
 * the bubble back to pending). */
function retry() {
  armed.value = false
  void resolve()
}
</script>

<template>
  <div
    v-if="offer"
    data-testid="merge-offer-bubble"
    :data-status="offer.status"
    class="mx-2 flex items-center gap-2 rounded-md border px-3 py-2 text-xs"
    :class="
      offer.status === 'merged'
        ? 'border-emerald-800/60 bg-emerald-950/30 text-emerald-300'
        : offer.status === 'error'
          ? 'border-red-900/50 bg-red-950/20 text-red-300'
          : 'border-zinc-800 bg-zinc-900/80 text-zinc-300'
    "
  >
    <CheckCheck
      v-if="offer.status === 'merged'"
      class="h-3.5 w-3.5 shrink-0"
    />
    <GitMerge v-else class="h-3.5 w-3.5 shrink-0 text-zinc-400" />
    <span class="min-w-0 flex-1 truncate">
      <template v-if="offer.status === 'merged'">
        {{ label }} merged to main
      </template>
      <template v-else-if="disabled">
        Agent {{ offer.blueId }} finished — merge no longer available
      </template>
      <template v-else>
        Agent {{ offer.blueId }} finished — merge {{ label }} to main?
      </template>
    </span>
    <span
      v-if="offer.detail && offer.status !== 'merged'"
      class="min-w-0 truncate text-zinc-500"
      :title="offer.detail"
    >
      {{ offer.detail }}
    </span>
    <button
      v-if="offer.status === 'error'"
      class="flex shrink-0 items-center gap-1.5 rounded border border-zinc-700 px-2 py-1 text-sky-300 transition-colors hover:bg-zinc-800"
      title="Retry — re-checks whether the merge can still run"
      @click="retry"
    >
      <RotateCcw class="h-3 w-3" />
      Retry
    </button>
    <button
      v-else-if="!disabled"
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
  </div>
</template>
