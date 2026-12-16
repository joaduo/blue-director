<script setup lang="ts">
import { computed } from 'vue'
import { Link2, Link2Off } from 'lucide-vue-next'
import { useConversationsStore } from '../../stores/conversations'
import { useLiveStore } from '../../stores/live'

/** Link/unlink this tab from the server-current conversation
 * (docs/reference/event-bus.md §11). Coupled (default): follows every switch.
 * Independent: stays on the conversation shown here; picking another
 * one moves only this tab. The pin is per tab (sessionStorage). */
const convs = useConversationsStore()
const live = useLiveStore()

const tip = computed(() =>
  convs.decoupled
    ? 'Independent — click to follow server current again.'
    : 'Following server current — click to keep this conversation independent.'
)
</script>

<template>
  <button
    :title="tip"
    :aria-pressed="convs.decoupled ? 'true' : 'false'"
    data-testid="focus-toggle"
    class="shrink-0 rounded-md p-1.5 transition-colors"
    :class="
      convs.decoupled
        ? 'bg-amber-400/10 text-amber-400 hover:bg-amber-400/20'
        : 'text-zinc-400 hover:bg-zinc-800 hover:text-zinc-100'
    "
    @click.stop="live.setDecoupled(!convs.decoupled)"
  >
    <Link2Off v-if="convs.decoupled" class="h-3.5 w-3.5" />
    <Link2 v-else class="h-3.5 w-3.5" />
  </button>
</template>
