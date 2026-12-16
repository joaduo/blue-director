<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { agent, type VersionInfo } from '../../services/api'

// The payload is frozen per server process — one fetch on mount is
// enough; a refresh only reports something new after a stack restart
// and a page reload.
const info = ref<VersionInfo | null>(null)

onMounted(() => {
  agent
    .version()
    .then((v) => {
      if (v.sha && v.sha !== 'unknown') info.value = v
    })
    .catch(() => {})
})

const sha7 = computed(() => info.value?.sha.slice(0, 7) ?? '')

const commitTime = computed(() => {
  const d = new Date(info.value?.date ?? '')
  if (Number.isNaN(d.getTime())) return ''
  return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
})

const label = computed(() =>
  [info.value?.branch, sha7.value, commitTime.value]
    .filter((p) => p && p !== 'unknown')
    .join(' · ')
)

const tip = computed(() => {
  const v = info.value
  if (!v) return ''
  const lines = [
    `Stack version — ${v.branch} @ ${sha7.value}`,
    `sha: ${v.sha}`,
    `committed: ${v.date}`,
  ]
  if (v.dirty) lines.push('dirty working tree')
  return lines.join('\n')
})
</script>

<template>
  <div
    v-if="info"
    :title="tip"
    class="mt-auto flex flex-col items-center gap-1.5"
  >
    <div class="h-px w-6 bg-zinc-800" />
    <span
      class="rotate-180 font-mono text-[9px] leading-none text-zinc-600 [writing-mode:vertical-rl]"
      >{{ label }}</span
    >
  </div>
</template>
