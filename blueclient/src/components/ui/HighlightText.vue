<script setup lang="ts">
import { computed } from 'vue'

/** Renders ``text`` with the query's case-insensitive occurrences
 * wrapped in <mark>; ``activeStart`` (char offset of the current
 * match, or null) picks the strong highlight. */
const props = withDefaults(
  defineProps<{
    text: string
    query: string
    activeStart?: number | null
  }>(),
  { activeStart: null }
)

const parts = computed(() => {
  const q = props.query.trim().toLowerCase()
  const out: { text: string; mark: boolean; start: number }[] = []
  if (!q) return [{ text: props.text, mark: false, start: -1 }]
  const lower = props.text.toLowerCase()
  let i = 0
  while (i < props.text.length) {
    const j = lower.indexOf(q, i)
    if (j < 0) break
    if (j > i) out.push({ text: props.text.slice(i, j), mark: false, start: -1 })
    out.push({ text: props.text.slice(j, j + q.length), mark: true, start: j })
    i = j + q.length
  }
  if (i < props.text.length)
    out.push({ text: props.text.slice(i), mark: false, start: -1 })
  return out
})
</script>

<template>
  <span>
    <template v-for="(p, k) in parts" :key="k">
      <mark
        v-if="p.mark"
        class="rounded-sm"
        :class="
          p.start === activeStart
            ? 'bg-amber-400 text-zinc-900'
            : 'bg-amber-500/25 text-inherit'
        "
        >{{ p.text }}</mark
      >
      <template v-else>{{ p.text }}</template>
    </template>
  </span>
</template>
