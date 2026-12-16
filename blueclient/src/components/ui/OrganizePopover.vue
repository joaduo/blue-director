<script setup lang="ts">
import { computed, ref } from 'vue'
import { Check, X } from 'lucide-vue-next'
import IconButton from './IconButton.vue'

const props = defineProps<{
  x: number
  y: number
  /** The conversation being filed — shown as the popover's heading. */
  title: string
  /** Its current filing — editable copies on open, saved wholesale. */
  projects: string[]
  tags: string[]
  /** The project registry's names — the only allowed project chips. */
  projectOptions: string[]
}>()

const emit = defineEmits<{
  save: [fields: { projects: string[]; tags: string[] }]
  close: []
}>()

const projects = ref([...props.projects])
const tags = ref([...props.tags])
const projectInput = ref('')
const tagInput = ref('')

/** Fixed panel clamped to the viewport like the other floating
 * layers — teleported, the drawer's backdrop-blur would re-root it. */
const W = 288
const H = 260
const style = computed(() => ({
  left: `${Math.max(8, Math.min(props.x, window.innerWidth - W - 8))}px`,
  top: `${Math.max(8, Math.min(props.y, window.innerHeight - H - 8))}px`,
}))

/** Enter with text adds the chip (projects only accept registry
 * names); Enter on an empty field commits the whole popover. */
function addProject() {
  const name = projectInput.value.trim()
  if (!name) return commit()
  if (!props.projectOptions.includes(name)) return
  if (!projects.value.includes(name)) projects.value.push(name)
  projectInput.value = ''
}

function addTag() {
  const t = tagInput.value.trim()
  if (!t) return commit()
  if (!tags.value.includes(t)) tags.value.push(t)
  tagInput.value = ''
}

function dropProject(p: string) {
  projects.value = projects.value.filter((x) => x !== p)
}

function dropTag(t: string) {
  tags.value = tags.value.filter((x) => x !== t)
}

function commit() {
  emit('save', { projects: [...projects.value], tags: [...tags.value] })
}
</script>

<!-- The conversations drawer's "Organize…" editor: project chips
     restricted to registry names plus free-form tag chips. Saving
     posts both lists wholesale — each field replaces the filing. -->
<template>
  <Teleport to="body">
    <div
      class="fixed inset-0 z-40"
      @click="emit('close')"
      @contextmenu.prevent="emit('close')"
    />
    <div
      class="fixed z-50 w-72 rounded-md border border-zinc-700 bg-zinc-900 p-3 shadow-xl"
      :style="style"
      data-testid="organize-popover"
    >
      <div class="mb-2 truncate text-xs font-medium text-zinc-200">
        {{ title }}
      </div>
      <div class="text-[10px] font-medium uppercase tracking-wider text-zinc-500">
        Projects
      </div>
      <div class="mt-1 flex flex-wrap items-center gap-1">
        <span
          v-for="p in projects"
          :key="p"
          class="flex items-center gap-0.5 rounded-full bg-amber-400/10 px-1.5 py-px text-[10px] text-amber-300"
        >
          {{ p }}
          <button
            class="rounded-full p-px hover:bg-amber-400/20"
            :title="`Remove project ${p}`"
            @click="dropProject(p)"
          >
            <X class="h-2.5 w-2.5" />
          </button>
        </span>
        <input
          v-model="projectInput"
          list="organize-projects"
          class="min-w-0 flex-1 rounded border border-zinc-700 bg-zinc-950 px-1.5 py-0.5 text-[11px] outline-none focus:border-amber-500/50"
          placeholder="Project name…"
          title="File under a project — only registered names (list); Enter adds it, Enter on empty saves"
          @keydown.enter.prevent="addProject"
          @keydown.esc="emit('close')"
        />
        <datalist id="organize-projects">
          <option v-for="p in projectOptions" :key="p" :value="p" />
        </datalist>
      </div>
      <div
        class="mt-2 text-[10px] font-medium uppercase tracking-wider text-zinc-500"
      >
        Tags
      </div>
      <div class="mt-1 flex flex-wrap items-center gap-1">
        <span
          v-for="t in tags"
          :key="t"
          class="flex items-center gap-0.5 rounded-full bg-sky-400/10 px-1.5 py-px text-[10px] text-sky-300"
        >
          #{{ t }}
          <button
            class="rounded-full p-px hover:bg-sky-400/20"
            :title="`Remove tag ${t}`"
            @click="dropTag(t)"
          >
            <X class="h-2.5 w-2.5" />
          </button>
        </span>
        <input
          v-model="tagInput"
          class="min-w-0 flex-1 rounded border border-zinc-700 bg-zinc-950 px-1.5 py-0.5 text-[11px] outline-none focus:border-sky-500/50"
          placeholder="Free-form tag…"
          title="Add a free-form tag — Enter adds it, Enter on empty saves"
          @keydown.enter.prevent="addTag"
          @keydown.esc="emit('close')"
        />
      </div>
      <div class="mt-3 flex justify-end gap-1">
        <IconButton tip="Cancel — leave the filing unchanged" @click="emit('close')">
          <X class="h-3.5 w-3.5" />
        </IconButton>
        <IconButton
          tip="Save filing — projects + tags replace the current ones"
          class="text-emerald-300"
          data-testid="organize-save"
          @click="commit"
        >
          <Check class="h-3.5 w-3.5" />
        </IconButton>
      </div>
    </div>
  </Teleport>
</template>
