<script setup lang="ts">
import { LoaderCircle } from 'lucide-vue-next'
</script>

<!-- Live probe in flight: shimmer in place of git state. -->
<template>
  <div
    class="mt-0.5 flex items-center gap-1.5 pl-8"
    title="Probing live git state, sessions and actions…"
    data-testid="probe-pending"
  >
    <span class="h-1.5 w-1.5 shrink-0 animate-pulse rounded-full bg-zinc-600" />
    <span class="h-2 w-16 animate-pulse rounded bg-zinc-800" />
    <span class="h-2 w-10 animate-pulse rounded bg-zinc-800/70" />
    <LoaderCircle class="ml-auto h-3 w-3 shrink-0 animate-spin text-zinc-600" />
  </div>
</template>
