<script setup lang="ts">
import { computed, ref } from 'vue'
import {
  Archive,
  EllipsisVertical,
  LoaderCircle,
  Undo2,
} from 'lucide-vue-next'
import IconButton from './IconButton.vue'
import {
  actionGerunds,
  useProjectTreeStore,
} from '../../stores/projectTree'
import type { ProjectCheckout, ProjectOverview } from '../../types'

/** A checkout's row actions (projects drawer): 'Return to main' is a
 * standalone two-step icon — the merge affordances moved to the
 * plan rows; the three-dots menu only appears on a dirty checkout
 * and holds 'archive dirty' alone. Two-step confirm: first click
 * arms (icon/label goes red, tip becomes "Confirm …"), the second
 * executes; the backdrop disarms. While an op runs, the row swaps
 * to a spinner and neither control opens. */
const props = defineProps<{ p: ProjectOverview; c: ProjectCheckout }>()
const tree = useProjectTreeStore()
const open = ref(false)

type Action = 'cleanup' | 'archive_dirty'

const labels: Record<Action, string> = {
  cleanup: 'Return to main',
  archive_dirty: 'Archive dirty work',
}

const confirmLabels: Record<Action, string> = {
  cleanup: 'Confirm return to main',
  archive_dirty: 'Confirm archive',
}

function armed(a: Action): boolean {
  return tree.confirming === `${props.p.name}:${props.c.name}:${a}`
}

/** The cleanup action gates on the claim verdict; archive only
 * needs a provisioned, idle checkout — it is the dirty remedy, not
 * one of the gated actions. */
function enabled(a: Action): boolean {
  if (tree.busy) return false
  if (a === 'archive_dirty') return !!props.c.provisioned && !props.c.busy
  return props.c.actions.enabled
}

function tip(a: Action): string {
  const name = labels[a]
  if (a === 'archive_dirty') {
    if (!props.c.provisioned)
      return `${name} disabled — checkout is not provisioned yet`
    if (props.c.busy)
      return `${name} disabled — an agent is working here`
  } else if (!props.c.actions.enabled) {
    return `${name} disabled — ${props.c.actions.reason}`
  }
  if (armed(a)) return `Confirm ${name} — click again to run it`
  const hints: Record<Action, string> = {
    cleanup:
      'return the checkout to the synced default branch and drop merged local branches',
    archive_dirty:
      'snapshot uncommitted work onto an archive-dirty branch',
  }
  return `${name} — ${hints[a]}`
}

/** The repo op in flight on this checkout (`busy` already gates the
 * actions) — the cleanup icon swaps to a spinner + gerund tip and
 * the menu can't open mid-op. */
const runningOp = computed(() =>
  tree.runningOp(props.p.name, props.c.name)
)

function run(a: Action) {
  // First click arms; the second executes — close on dispatch so
  // the row's spinner reports the in-flight op.
  if (armed(a)) open.value = false
  void tree.action(props.p.name, props.c, a)
}

function close() {
  open.value = false
  tree.confirming = null
}
</script>

<template>
  <div class="relative flex items-center">
    <IconButton
      :armed="armed('cleanup')"
      :disabled="!enabled('cleanup') && !runningOp"
      :tip="
        runningOp === 'cleanup'
          ? `${actionGerunds.cleanup} — a repo op is in flight on this checkout`
          : tip('cleanup')
      "
      class="disabled:opacity-40"
      :class="
        armed('cleanup')
          ? 'text-red-300'
          : 'text-zinc-500 hover:text-emerald-300'
      "
      @click="run('cleanup')"
    >
      <LoaderCircle
        v-if="runningOp === 'cleanup'"
        class="h-3 w-3 animate-spin"
      />
      <Undo2 v-else class="h-3 w-3" />
    </IconButton>
    <IconButton
      v-if="c.dirty || open"
      :tip="
        runningOp === 'archive_dirty'
          ? `${actionGerunds.archive_dirty} — a repo op is in flight on this checkout`
          : 'Checkout actions — archive dirty work'
      "
      :active="open"
      @click="runningOp || open ? close() : (open = true)"
    >
      <LoaderCircle
        v-if="runningOp === 'archive_dirty'"
        class="h-3 w-3 animate-spin"
      />
      <EllipsisVertical v-else class="h-3 w-3" />
    </IconButton>
    <template v-if="open">
      <div class="fixed inset-0 z-40" @click="close" />
      <div
        class="absolute right-0 top-full z-50 mt-1 min-w-56 rounded-md border border-zinc-700 bg-zinc-900 py-1 shadow-xl"
      >
        <div
          class="px-3 py-1.5 text-[10px] font-medium uppercase tracking-wider text-amber-300"
        >
          dirty — {{ c.files ?? 0 }} uncommitted file(s)
        </div>
        <button
          class="flex w-full items-center gap-2 px-3 py-1.5 text-left text-xs hover:bg-zinc-800 disabled:opacity-40 disabled:hover:bg-transparent"
          :class="
            armed('archive_dirty') ? 'text-red-300' : 'text-zinc-200'
          "
          :disabled="!enabled('archive_dirty')"
          :title="tip('archive_dirty')"
          @click="run('archive_dirty')"
        >
          <Archive class="h-3.5 w-3.5 shrink-0" />
          {{
            armed('archive_dirty')
              ? confirmLabels.archive_dirty
              : labels.archive_dirty
          }}
        </button>
      </div>
    </template>
  </div>
</template>
