<script setup lang="ts">
import { ListOrdered } from 'lucide-vue-next'
import { entryDot, queuedTip } from '../../stores/planQueues'
import type { PlanInfo, PlanQueueEntry, PlanQueueLane } from '../../types'

/** One canonical plan status marker, shared by every plan surface:
 * pending queue entries get the grey circled queue-list badge, other
 * entries keep their status dot, and a bare dispatch falls back to
 * the draft-row dot semantics. Presentational only — the caller
 * resolves entry/lane/dispatch. */
defineProps<{
  entry?: PlanQueueEntry | null
  lane?: PlanQueueLane | null
  dispatch?: PlanInfo['dispatch'] | null
}>()
</script>

<template>
  <span
    v-if="entry?.status === 'pending'"
    class="flex h-4 w-4 shrink-0 items-center justify-center rounded-full border border-zinc-500/80 text-zinc-400"
    :title="queuedTip(lane, entry)"
    data-testid="plan-queued-marker"
  >
    <ListOrdered class="h-2.5 w-2.5" />
  </span>
  <span
    v-else-if="entry"
    class="h-2 w-2 shrink-0 rounded-full"
    :class="entryDot(entry)"
    :title="`${entry.status}${entry.result ? ` — ${entry.result}` : ''}`"
  />
  <span
    v-else-if="dispatch"
    class="h-2 w-2 shrink-0 rounded-full"
    :class="
      !dispatch.done
        ? 'animate-pulse bg-amber-400'
        : dispatch.state === 'error'
          ? 'bg-red-500'
          : dispatch.state === 'interrupted'
            ? 'bg-zinc-500'
            : 'bg-emerald-400'
    "
    :title="`agent ${dispatch.blue_id} ${dispatch.state}`"
  />
</template>
