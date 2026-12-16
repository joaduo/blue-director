<script setup lang="ts">
import { computed } from 'vue'
import { renderMarkdown } from '../../services/markdown'
import './markdown.css'

const props = defineProps<{ source: string }>()
const html = computed(() => renderMarkdown(props.source))
</script>

<!-- Rendered markdown (sanitized in services/markdown.ts). -->
<template>
  <div class="md-render px-4 pb-6 pt-3" data-testid="plan-rendered" v-html="html" />
</template>
