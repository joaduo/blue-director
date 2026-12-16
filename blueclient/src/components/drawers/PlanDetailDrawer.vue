<script setup lang="ts">
import { defineAsyncComponent } from 'vue'
import {
  ArrowLeft,
  BookOpen,
  Bot,
  Brain,
  Check,
  CircleAlert,
  CircleCheck,
  Columns2,
  FileCode,
  GitMerge,
  ListPlus,
  LoaderCircle,
  Rocket,
  SquareTerminal,
  Trash2,
} from 'lucide-vue-next'
import DrawerShell from '../ui/DrawerShell.vue'
import IconButton from '../ui/IconButton.vue'
import PlanStatusMarker from '../ui/PlanStatusMarker.vue'
// marked + highlight.js + DOMPurify load on first plan open, not boot.
const MarkdownView = defineAsyncComponent(
  () => import('../markdown/MarkdownView.vue')
)
const MarkdownSourceView = defineAsyncComponent(
  () => import('../markdown/MarkdownSourceView.vue')
)
import { usePlanDispatch } from '../../composables/usePlanDispatch'
import { useAgentChatsStore } from '../../stores/agentChats'
import { useAgentsStore } from '../../stores/agents'
import { usePlansStore } from '../../stores/plans'
import { usePlanQueuesStore } from '../../stores/planQueues'

const emit = defineEmits<{ close: [] }>()

const plans = usePlansStore()
const agents = useAgentsStore()
const agentChats = useAgentChatsStore()
const queues = usePlanQueuesStore()

const {
  project,
  confirmingDelete,
  inflight,
  feedback,
  backendMenu,
  modelMenu,
  backend,
  model,
  showBackend,
  targetBackend,
  backendModels,
  showModel,
  defaultModelLabel,
  backendTip,
  modelTip,
  needsProject,
  canDispatch,
  previewPlan,
  previewQueueStatus,
  canEnqueue,
  enqueueTip,
  base,
  pickBackend,
  pickModel,
  openAgentChat,
  dispatch,
  enqueue,
  toggleView,
  toggleRenderColumn,
  removePlan,
} = usePlanDispatch()
</script>

<!-- Second column: the plan detail deploys right of whichever list
     spawned it (global plans drawer or a conversation's branch), so
     select → open → dispatch stays near the mouse. -->
<template>
  <DrawerShell
    v-if="plans.preview"
    resize-key="planDetail"
    @close="emit('close')"
  >
    <template #title>
      <IconButton tip="Back to plans (Esc) - Closes the plan draft" @click="emit('close')">
        <ArrowLeft class="h-4 w-4" />
      </IconButton>
      <span
        class="truncate text-xs text-zinc-300"
        :title="plans.preview.path"
        data-testid="plan-detail-name"
        >{{ base(plans.preview.path) }}</span
      >
      <PlanStatusMarker
        :entry="previewQueueStatus?.entry"
        :lane="previewQueueStatus?.lane"
        :dispatch="previewPlan?.dispatch"
      />
    </template>
    <template #actions>
      <IconButton
        :tip="
          plans.viewMode === 'rendered'
            ? 'Show source - Syntax-highlighted raw markdown'
            : 'Show rendered - Formatted markdown view'
        "
        class="hover:text-sky-300"
        @click="toggleView"
      >
        <FileCode v-if="plans.viewMode === 'rendered'" class="h-4 w-4" />
        <BookOpen v-else class="h-4 w-4" />
      </IconButton>
      <IconButton
        :active="plans.renderOpen"
        :tip="
          plans.renderOpen
            ? 'Close side preview - Hides the rendered column'
            : 'Side preview - Opens the rendered markdown in a column to the right'
        "
        @click="toggleRenderColumn"
      >
        <Columns2 class="h-4 w-4" />
      </IconButton>
    </template>
    <div class="flex h-full flex-col">
      <div
        v-if="needsProject || agents.projects.length || showBackend || showModel"
        class="flex flex-wrap items-center gap-x-1.5 gap-y-1 px-3 py-2"
      >
        <select
          v-if="agents.projects.length"
          v-model="project"
          class="min-w-0 flex-1 rounded-md border border-zinc-700 bg-zinc-900 px-2 py-1 text-xs text-zinc-200 outline-none focus:border-sky-600"
          title="Associated project — the dispatch default and the drawers' group/filter dimension; saved on pick"
        >
          <option :value="null">No project</option>
          <option
            v-for="p in agents.projects"
            :key="p.name"
            :value="p.name"
          >
            {{ p.name }}
          </option>
        </select>
        <div v-if="showBackend" class="relative shrink-0">
          <button
            class="flex items-center gap-1.5 rounded-md border border-zinc-700 bg-zinc-900 px-2 py-1 text-xs text-zinc-200 transition-colors hover:border-zinc-600"
            :title="backendTip"
            @click="backendMenu = !backendMenu"
          >
            <Bot class="h-3.5 w-3.5 shrink-0 text-zinc-400" />
            <span class="max-w-28 truncate">{{ targetBackend }}</span>
          </button>
          <template v-if="backendMenu">
            <div class="fixed inset-0 z-40" @click="backendMenu = false" />
            <div
              class="absolute left-0 top-full z-50 mt-1 min-w-44 rounded-md border border-zinc-700 bg-zinc-900 py-1 shadow-xl"
              data-testid="backend-menu"
            >
              <div
                class="px-3 py-1.5 text-[10px] font-medium uppercase tracking-wider text-zinc-500"
              >
                Dispatch backend
              </div>
              <button
                v-for="b in plans.backends"
                :key="b"
                class="flex w-full items-center gap-2 px-3 py-1.5 text-left text-xs text-zinc-200 hover:bg-zinc-800"
                :title="`Dispatch on ${b}${b === plans.defaultBackend ? ' — the server default' : ''}`"
                @click="pickBackend(b)"
              >
                <Check
                  class="h-3.5 w-3.5 shrink-0"
                  :class="backend === b ? 'text-sky-400' : 'invisible'"
                />
                <span class="min-w-0 truncate">{{ b }}</span>
                <span
                  v-if="b === plans.defaultBackend"
                  class="ml-auto shrink-0 text-[10px] text-zinc-500"
                  >default</span
                >
              </button>
            </div>
          </template>
        </div>
        <div v-if="showModel" class="relative shrink-0">
          <IconButton
            :active="modelMenu"
            :tip="modelTip"
            @click="modelMenu = !modelMenu"
          >
            <Brain class="h-4 w-4" />
          </IconButton>
          <template v-if="modelMenu">
            <div class="fixed inset-0 z-40" @click="modelMenu = false" />
            <div
              class="absolute right-0 top-full z-50 mt-1 min-w-44 rounded-md border border-zinc-700 bg-zinc-900 py-1 shadow-xl"
              data-testid="model-menu"
            >
              <div
                class="px-3 py-1.5 text-[10px] font-medium uppercase tracking-wider text-zinc-500"
              >
                Dispatch model
              </div>
              <button
                class="flex w-full items-center gap-2 px-3 py-1.5 text-left text-xs text-zinc-200 hover:bg-zinc-800"
                :title="`Use ${targetBackend}'s default model`"
                @click="pickModel(null)"
              >
                <Check
                  class="h-3.5 w-3.5 shrink-0"
                  :class="model === null ? 'text-sky-400' : 'invisible'"
                />
                <span class="min-w-0 truncate">{{ defaultModelLabel }}</span>
              </button>
              <button
                v-for="m in backendModels!.models"
                :key="m.value"
                class="flex w-full items-center gap-2 px-3 py-1.5 text-left text-xs text-zinc-200 hover:bg-zinc-800"
                :title="`Dispatch on ${targetBackend} ${m.name || m.value} (${m.value})`"
                @click="pickModel(m.value)"
              >
                <Check
                  class="h-3.5 w-3.5 shrink-0"
                  :class="model === m.value ? 'text-sky-400' : 'invisible'"
                />
                <span class="min-w-0 truncate">{{ m.name || m.value }}</span>
              </button>
            </div>
          </template>
        </div>
        <IconButton
          v-if="previewPlan?.dispatch?.blue_id"
          :active="agentChats.activeRef === previewPlan.dispatch.blue_id"
          :tip="
            agentChats.activeRef === previewPlan.dispatch.blue_id
              ? 'Hide agent chat — returns to the secretary stage'
              : agentChats.chats.some(
                    (c) => c.ref === previewPlan?.dispatch?.blue_id
                  )
                ? 'Switch to this agent chat'
                : 'Open agent chat — full history, messages, dictation'
          "
          :class="
            agentChats.activeRef === previewPlan.dispatch.blue_id
              ? ''
              : 'text-zinc-400 hover:text-sky-300'
          "
          @click="openAgentChat(previewPlan!)"
        >
          <SquareTerminal class="h-4 w-4" />
        </IconButton>
        <IconButton
          v-if="previewPlan && queues.mergeablePlan(previewPlan)"
          :armed="queues.confirmingMerge === previewPlan.path"
          :tip="
            queues.confirmingMerge === previewPlan.path
              ? 'Confirm merge — click again to run it'
              : 'Merge to main — lands this plan’s pushed branch on the repo default'
          "
          :class="
            queues.confirmingMerge === previewPlan.path
              ? 'text-red-300'
              : 'text-zinc-400 hover:text-emerald-300'
          "
          :disabled="queues.busy"
          @click="queues.mergePlan(previewPlan)"
        >
          <GitMerge class="h-4 w-4" />
        </IconButton>
        <IconButton
          v-if="previewPlan"
          :armed="confirmingDelete === previewPlan.path"
          :tip="
            confirmingDelete === previewPlan.path
              ? previewPlan.dispatch?.blue_id
                ? 'Confirm delete — removes the .md file and purges its agent session'
                : 'Confirm delete — removes the .md file'
              : 'Delete plan draft'
          "
          :class="
            confirmingDelete === previewPlan.path
              ? 'text-red-300'
              : 'text-zinc-400 hover:text-red-300'
          "
          @click="removePlan(previewPlan)"
        >
          <Trash2 class="h-4 w-4" />
        </IconButton>
        <div class="ml-auto flex items-center gap-1.5">
          <LoaderCircle
            v-if="inflight"
            class="h-3.5 w-3.5 animate-spin text-zinc-400"
            :title="inflight === 'dispatch' ? 'Dispatching…' : 'Enqueuing…'"
          />
          <button
            class="flex items-center rounded-md p-1.5 transition-colors"
            :class="
              !canEnqueue || inflight
                ? 'cursor-not-allowed bg-zinc-800 text-zinc-600'
                : 'bg-amber-500/20 text-amber-300 hover:bg-amber-500/30'
            "
            :disabled="!canEnqueue || !!inflight"
            :title="enqueueTip"
            @click="enqueue()"
          >
            <ListPlus class="h-3.5 w-3.5" />
          </button>
          <button
            class="relative flex items-center rounded-md p-1.5 transition-colors"
            :class="
              !canDispatch || inflight
                ? 'cursor-not-allowed bg-zinc-800 text-zinc-600'
                : plans.confirming === plans.preview.path
                  ? 'bg-amber-500/20 text-amber-300'
                  : 'bg-sky-500/20 text-sky-300 hover:bg-sky-500/30'
            "
            :disabled="!canDispatch || !!inflight"
            :title="
              !canDispatch
                ? 'Pick a project first'
                : plans.confirming === plans.preview.path
                  ? 'Confirm dispatch to the coding agent'
                  : 'Dispatch to the coding agent'
            "
            @click="dispatch(plans.preview!.path)"
          >
            <Rocket class="h-3.5 w-3.5" />
            <span
              v-if="plans.confirming === plans.preview.path"
              class="absolute -right-0.5 -top-0.5 flex h-3 w-3 items-center justify-center rounded-full bg-red-500 text-[8px] font-bold leading-none text-white"
              >?</span
            >
          </button>
        </div>
      </div>
      <div
        v-if="feedback"
        class="flex items-start gap-1.5 px-3 py-1.5 text-[11px]"
        :class="
          feedback.kind === 'error'
            ? 'bg-red-500/10 text-red-300'
            : feedback.kind === 'pending'
              ? 'bg-amber-500/10 text-amber-300'
              : 'bg-emerald-500/10 text-emerald-300'
        "
        data-testid="dispatch-feedback"
      >
        <CircleAlert
          v-if="feedback.kind === 'error'"
          class="mt-px h-3.5 w-3.5 shrink-0"
        />
        <LoaderCircle
          v-else-if="feedback.kind === 'pending'"
          class="mt-px h-3.5 w-3.5 shrink-0 animate-spin"
        />
        <CircleCheck v-else class="mt-px h-3.5 w-3.5 shrink-0" />
        <span class="min-w-0 flex-1 break-words">{{ feedback.text }}</span>
      </div>
      <div class="min-h-0 flex-1 overflow-y-auto">
        <MarkdownView
          v-if="plans.viewMode === 'rendered'"
          :source="plans.preview.content"
        />
        <MarkdownSourceView v-else :source="plans.preview.content" />
      </div>
    </div>
  </DrawerShell>
</template>
