<script setup lang="ts">
import {
  CircleAlert,
  CircleCheck,
  LoaderCircle,
} from 'lucide-vue-next'
import { useUiStore, type ToastKind } from '../../stores/ui'

const ui = useUiStore()

const KIND_CLASS: Record<ToastKind, string> = {
  info: 'border-zinc-700 bg-zinc-900/95 text-zinc-200',
  success: 'border-emerald-500/40 bg-emerald-950/90 text-emerald-200',
  error: 'border-red-500/40 bg-red-950/90 text-red-200',
  pending: 'border-amber-500/40 bg-zinc-900/95 text-amber-200',
}
</script>

<template>
  <div
    class="pointer-events-none fixed left-1/2 top-4 z-50 flex w-80 -translate-x-1/2 flex-col gap-2"
  >
    <div
      v-for="t in ui.toasts"
      :key="t.id"
      class="pointer-events-auto flex items-center gap-2 rounded-md border px-3 py-2 text-xs shadow-lg"
      :class="KIND_CLASS[t.kind]"
      data-testid="toast"
      :data-kind="t.kind"
    >
      <LoaderCircle
        v-if="t.kind === 'pending'"
        class="h-3.5 w-3.5 shrink-0 animate-spin"
      />
      <CircleCheck
        v-else-if="t.kind === 'success'"
        class="h-3.5 w-3.5 shrink-0"
      />
      <CircleAlert
        v-else-if="t.kind === 'error'"
        class="h-3.5 w-3.5 shrink-0"
      />
      <span class="min-w-0 flex-1">{{ t.text }}</span>
      <button
        v-if="t.action"
        class="shrink-0 rounded border border-zinc-600 px-1.5 py-0.5 text-[10px] text-sky-300 transition-colors hover:bg-zinc-800 hover:text-sky-200"
        @click="t.action && (t.action.run(), ui.dismissToast(t.id))"
      >
        {{ t.action.label }}
      </button>
    </div>
  </div>
</template>
