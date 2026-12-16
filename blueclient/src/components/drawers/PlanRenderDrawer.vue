<script setup lang="ts">
import { defineAsyncComponent } from 'vue'
import { Eye } from 'lucide-vue-next'
import DrawerShell from '../ui/DrawerShell.vue'
const MarkdownView = defineAsyncComponent(
  () => import('../markdown/MarkdownView.vue')
)
import { usePlansStore } from '../../stores/plans'

const emit = defineEmits<{ close: [] }>()
const plans = usePlansStore()
</script>

<!-- Third column: the open plan's rendered markdown, right of the
     detail column (which shows the raw source meanwhile) for
     side-by-side reading. Open state: `plans.renderOpen`. -->
<template>
  <DrawerShell
    v-if="plans.preview"
    resize-key="planRender"
    @close="emit('close')"
  >
    <template #title>
      <Eye class="h-3.5 w-3.5 shrink-0 text-zinc-500" />
      <span
        class="truncate text-xs text-zinc-300"
        :title="plans.preview.path"
        >{{ plans.preview.path.split('/').pop() }}</span
      >
    </template>
    <MarkdownView :source="plans.preview.content" />
  </DrawerShell>
</template>
