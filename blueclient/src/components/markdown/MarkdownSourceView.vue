<script setup lang="ts">
import { computed } from 'vue'
import { highlightMarkdownSource } from '../../services/markdown'
import './markdown.css'

const props = defineProps<{ source: string }>()
const html = computed(() => highlightMarkdownSource(props.source))
</script>

<!-- Read-only, syntax-highlighted markdown source. Kept as its own
     component (`source` in, nothing out) so an editor (e.g.
     CodeMirror) can replace it without touching the drawers. -->
<template>
  <pre
    class="md-source hljs whitespace-pre-wrap break-words px-3 pb-4 pt-2 font-mono text-[11px] leading-relaxed"
    data-testid="plan-raw"
  ><code v-html="html" /></pre>
</template>
