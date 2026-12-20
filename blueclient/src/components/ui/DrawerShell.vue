<script setup lang="ts">
import { computed } from 'vue'
import { X } from 'lucide-vue-next'
import IconButton from './IconButton.vue'
import { useIsDesktop } from '../../composables/useViewport'
import { useResizableWidth } from '../../composables/useResizableWidth'

const props = defineProps<{
  /** Plain uppercase label — the `title` slot replaces it for custom
   * left-side content (e.g. a back arrow + filename). */
  title?: string
  /** Enables the edge-drag resize handle; the width persists under
   * `settings.drawerWidths[resizeKey]` (one key per drawer column). */
  resizeKey?: string
  /** Floats the drawer as an overlay column on desktop too — higher
   * z, keeps its shadow, doesn't push the stage — instead of docking
   * inline (the unpinned mode of a pinnable drawer). Below `sm` the
   * drawer overlays either way, so the flag changes nothing there. */
  floating?: boolean
}>()
const emit = defineEmits<{ close: [] }>()

const desktop = useIsDesktop()
const { width, startResize, resetWidth } = useResizableWidth(
  props.resizeKey
)

/** Persisted width only applies inline (sm+) — below sm the drawer
 * overlays from the left and keeps its `w-80 max-w-[88vw]` shape. */
const asideStyle = computed(() =>
  width.value && desktop.value ? { width: `${width.value}px` } : {}
)

/** Floating is a desktop concept — below `sm` the mobile overlay
 * (scrim + absolute panel) already covers it, so the flag only
 * swaps the desktop branch. */
const overlay = computed(() => !!props.floating && desktop.value)
</script>

<!-- Inline panel from sm up: sits in the app's flex row and pushes
     the chat stage (both stay visible, nothing hidden underneath).
     Every drawer anchors left and stacks as a column expanding
     rightward — a later column (plan detail) sits right of the one
     that spawned it. Below sm an inline w-80 would crush the chat,
     so it overlays from the left (max-w-[88vw]) over a dimmed scrim
     that closes on tap — the stage can't silently swallow taps and
     the uncovered strip is an obvious affordance. `backdrop-blur`
     stays off the mobile branch (mobile-WebKit compositing issues;
     the bg is ~opaque anyway). `resizeKey` adds a col-resize handle
     on the right edge (inline mode only) — drag resizes,
     double-click resets, both persisted per key. `floating` keeps
     the overlay shape on desktop as well (z-40 over the docked
     columns, still resizable) — the floating panel takes no scrim:
     it closes on X/Esc or after a jump, never on a stage tap. -->
<template>
  <div
    v-if="!overlay"
    class="absolute inset-0 z-20 bg-black/60 sm:hidden"
    data-testid="drawer-scrim"
    aria-hidden="true"
    @click="emit('close')"
  />
  <aside
    class="absolute left-0 top-0 flex h-full w-80 max-w-[88vw] shrink-0 flex-col border-r border-zinc-800 bg-zinc-900/98 shadow-2xl"
    :class="
      overlay
        ? 'z-40 sm:max-w-none'
        : 'z-30 sm:relative sm:z-auto sm:max-w-none sm:shadow-none sm:backdrop-blur'
    "
    :style="asideStyle"
  >
    <header
      class="flex min-h-11 shrink-0 items-center justify-between border-b border-zinc-800 pl-[max(0.75rem,env(safe-area-inset-left))] pr-3 pt-[env(safe-area-inset-top)]"
    >
      <div class="flex min-w-0 flex-1 items-center gap-1">
        <slot name="title">
          <span
            class="text-xs font-medium uppercase tracking-wider text-zinc-400"
            >{{ title }}</span
          >
        </slot>
      </div>
      <div class="flex shrink-0 items-center gap-1">
        <slot name="actions" />
        <IconButton tip="Close (Esc)" @click="emit('close')">
          <X class="h-4 w-4" />
        </IconButton>
      </div>
    </header>
    <div
      class="min-h-0 flex-1 overflow-y-auto pb-[env(safe-area-inset-bottom)]"
    >
      <slot />
    </div>
    <div
      v-if="resizeKey"
      class="absolute -right-1 top-0 z-10 hidden h-full w-2 cursor-col-resize touch-none sm:block"
      :class="width ? 'bg-sky-500/15 hover:bg-sky-500/30' : 'hover:bg-sky-500/20'"
      title="Drag to resize — double-click resets to the default width"
      data-testid="drawer-resize-handle"
      @pointerdown="startResize"
      @dblclick="resetWidth"
    />
  </aside>
</template>
