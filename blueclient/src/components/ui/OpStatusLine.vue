<script setup lang="ts">
import { computed } from 'vue'
import { LoaderCircle } from 'lucide-vue-next'
import type { OpState } from '../../stores/ui'

/** A row/control's near-action op line: amber + spinner while in
 * flight, green on success, red on failure — spatially tied to the
 * control that ran it. */
const props = defineProps<{ op: OpState | null | undefined }>()

const color = computed(() =>
  props.op?.phase === 'pending'
    ? 'text-amber-300'
    : props.op?.phase === 'ok'
      ? 'text-emerald-300'
      : 'text-red-300'
)
</script>

<template>
  <span
    v-if="op"
    class="flex min-w-0 items-center gap-1"
    :class="color"
    data-testid="op-status"
    :data-phase="op.phase"
  >
    <LoaderCircle
      v-if="op.phase === 'pending'"
      class="h-3 w-3 shrink-0 animate-spin"
    />
    <span class="truncate" :title="op.text">{{ op.text }}</span>
  </span>
</template>
