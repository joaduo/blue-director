<script setup lang="ts">
import { onMounted, onUnmounted } from 'vue'
import { RefreshCw, Search } from 'lucide-vue-next'
import DrawerShell from '../ui/DrawerShell.vue'
import IconButton from '../ui/IconButton.vue'
import SearchRow from '../ui/SearchRow.vue'
import SortMenu from '../ui/SortMenu.vue'
import CheckoutRow from './CheckoutRow.vue'
import ProjectDetailColumn from './ProjectDetailColumn.vue'
import ProjectRow from './ProjectRow.vue'
import QueueLaneRow from './QueueLaneRow.vue'
import QueuedPlanRow from './QueuedPlanRow.vue'
import { useProjectRows } from '../../composables/useProjectRows'
import { useProjectTreeStore } from '../../stores/projectTree'

const emit = defineEmits<{ close: [] }>()

const tree = useProjectTreeStore()

const {
  searchOpen,
  query,
  sortOptions,
  sortToggles,
  toggleSearch,
  filteredProjects,
  rows,
  closeOnMobile,
  openAgent,
  openCheckoutAgent,
  openEntry,
} = useProjectRows({ close: () => emit('close') })

// The drawer's whole state is probed on the server per call — ask on
// open and let bus events (claims, queues, agent lifecycle) re-ask.
onMounted(() => {
  void tree.refresh()
})
// No orphaned overview stream once the drawer is gone.
onUnmounted(() => tree.cancel())
</script>

<template>
  <DrawerShell
    title="Projects"
    resize-key="projects"
    @close="emit('close')"
  >
    <template #actions>
      <SortMenu
        tip="Sort — ordering criterion and checkout toggles"
        :options="sortOptions"
        current="name"
        :toggles="sortToggles"
        @select="() => {}"
      />
      <IconButton
        tip="Search projects — filter by project or checkout name"
        :active="searchOpen"
        @click="toggleSearch"
      >
        <Search class="h-3.5 w-3.5" />
      </IconButton>
      <IconButton
        tip="Refresh — re-probe live git state, queues and claims"
        :disabled="tree.loading"
        @click="tree.refresh()"
      >
        <RefreshCw
          class="h-3.5 w-3.5"
          :class="tree.loading ? 'animate-spin' : ''"
        />
      </IconButton>
    </template>

    <SearchRow
      v-if="searchOpen"
      v-model="query"
      placeholder="Filter by project or checkout name…"
      @close="toggleSearch"
    />
    <ul class="pb-2">
      <template v-for="r in rows" :key="r.key">
        <ProjectRow
          v-if="r.kind === 'project'"
          :r="r"
          @open-agent="openCheckoutAgent(r.c)"
        />
        <CheckoutRow
          v-else-if="r.kind === 'checkout' && r.c"
          :r="r"
          @open-agent="openCheckoutAgent(r.c)"
        />
        <QueueLaneRow v-else-if="r.kind === 'queue' && r.lane" :r="r" />
        <QueuedPlanRow
          v-else-if="r.kind === 'plan' && r.e"
          :r="r"
          @open="openEntry(r)"
          @open-agent="openAgent(r.c, r.e)"
        />
      </template>
      <li
        v-if="!filteredProjects.length"
        class="px-3 py-6 text-center text-xs text-zinc-600"
      >
        {{
          tree.projects.length
            ? 'No projects match the filter.'
            : tree.loading
              ? 'Loading…'
              : 'No projects registered.'
        }}
      </li>
    </ul>
  </DrawerShell>

  <ProjectDetailColumn @close="closeOnMobile()" />
</template>
