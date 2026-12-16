<script setup lang="ts">
import { onMounted, ref, watch } from 'vue'
import {
  BellOff,
  CircleAlert,
  CircleCheck,
  OctagonX,
  SquareTerminal,
  Trash2,
} from 'lucide-vue-next'
import DrawerShell from '../ui/DrawerShell.vue'
import IconButton from '../ui/IconButton.vue'
import { useAgentChatsStore } from '../../stores/agentChats'
import { useAgentsStore } from '../../stores/agents'
import {
  useNotificationsStore,
  type AppNotification,
} from '../../stores/notifications'

const emit = defineEmits<{ close: [] }>()
const notifications = useNotificationsStore()
const agentChats = useAgentChatsStore()
const agents = useAgentsStore()

// Opening the drawer IS reading — unread resets to zero.
onMounted(() => notifications.markAllRead())
watch(
  () => notifications.items.length,
  () => notifications.markAllRead()
)

/** Two-step kill confirm (in-app, non-blocking — no dialogs). */
const confirming = ref<number | null>(null)

function killLabel(status: string): string {
  return (
    {
      killed: 'killed',
      gone: 'gone',
      stale: 'stale pid',
    }[status] ?? status
  )
}

async function onKill(n: AppNotification) {
  if (confirming.value !== n.id) {
    confirming.value = n.id
    setTimeout(() => {
      if (confirming.value === n.id) confirming.value = null
    }, 3000)
    return
  }
  confirming.value = null
  await notifications.kill(n)
}

function timeOf(ts: number): string {
  return new Date(ts).toLocaleTimeString([], {
    hour: '2-digit',
    minute: '2-digit',
  })
}

/** An op_result entry's link-back — opens the session's agent chat. */
function openSession(n: AppNotification) {
  if (!n.blueId) return
  const s = agents.items.find((x) => x.blue_id === n.blueId)
  agentChats.toggleChat(
    s ?? { blue_id: n.blueId, plan_path: n.plan_path, title: n.title }
  )
}
</script>

<template>
  <DrawerShell
    title="Notifications"
    resize-key="notifications"
    @close="emit('close')"
  >
    <div
      v-if="!notifications.items.length"
      class="px-3 py-6 text-center text-xs text-zinc-600"
    >
      No notifications yet.
    </div>
    <ul class="flex-1 overflow-y-auto">
      <li
        v-for="n in notifications.items"
        :key="n.id"
        class="border-b border-zinc-800/60 px-3 py-2"
        :data-type="n.type"
      >
        <div class="flex items-start gap-2">
          <CircleCheck
            v-if="n.type === 'op_result' && n.kind === 'success'"
            class="mt-0.5 h-3.5 w-3.5 shrink-0 text-emerald-400"
          />
          <CircleAlert
            v-else-if="n.type === 'op_result' && n.kind === 'error'"
            class="mt-0.5 h-3.5 w-3.5 shrink-0 text-red-400"
          />
          <div class="min-w-0 flex-1">
            <div class="flex items-baseline gap-2">
              <span
                class="truncate text-xs font-medium"
                :class="
                  n.type === 'op_result'
                    ? n.kind === 'error'
                      ? 'text-red-200'
                      : 'text-emerald-200'
                    : 'text-zinc-200'
                "
                >{{ n.title }}</span
              >
              <span class="shrink-0 text-[10px] text-zinc-600">{{
                timeOf(n.ts)
              }}</span>
            </div>
            <div
              v-if="n.detail"
              class="mt-0.5 text-[10px] text-zinc-500"
            >
              {{ n.detail }}
            </div>
            <ul
              v-if="n.processes?.length"
              class="mt-1 space-y-0.5"
            >
              <li
                v-for="p in n.processes"
                :key="p.pid"
                class="flex items-center gap-1.5 text-[10px]"
              >
                <span
                  class="shrink-0 rounded bg-zinc-800 px-1 font-mono text-zinc-400"
                  >{{ p.pid }}</span
                >
                <span
                  v-if="p.kind"
                  class="shrink-0 text-zinc-500"
                  >{{ p.kind }}</span
                >
                <span
                  v-if="p.ports?.length"
                  class="shrink-0 text-sky-400/80"
                  >{{ p.ports.map((x) => `:${x}`).join(',') }}</span
                >
                <span
                  v-if="p.user"
                  class="shrink-0 text-zinc-600"
                  >{{ p.user }}</span
                >
                <span
                  class="truncate font-mono text-zinc-600"
                  :title="p.cmd"
                  >{{ p.cmd }}</span
                >
                <span
                  v-if="n.killResult?.[String(p.pid)]"
                  class="shrink-0 text-amber-400"
                  >{{ killLabel(n.killResult[String(p.pid)]) }}</span
                >
              </li>
            </ul>
          </div>
          <div class="flex shrink-0 flex-col items-center gap-0.5">
            <IconButton
              v-if="n.blueId"
              tip="Open agent chat — the session this entry refers to"
              class="text-zinc-500 hover:text-sky-300"
              @click="openSession(n)"
            >
              <SquareTerminal class="h-3.5 w-3.5" />
            </IconButton>
            <IconButton
              v-if="n.processes?.length"
              :tip="
                confirming === n.id
                  ? 'Confirm kill — signal the listed pids (start-times re-verified)'
                  : 'Kill leftover processes — SIGTERM to the listed pids'
              "
              :armed="confirming === n.id"
              :disabled="n.killing"
              :class="
                confirming === n.id
                  ? 'text-red-400'
                  : 'text-zinc-500 hover:text-red-300'
              "
              @click="onKill(n)"
            >
              <OctagonX class="h-3.5 w-3.5" />
            </IconButton>
            <IconButton
              tip="Dismiss notification"
              class="text-zinc-600 hover:text-zinc-300"
              @click="notifications.dismiss(n.id)"
            >
              <BellOff class="h-3 w-3" />
            </IconButton>
          </div>
        </div>
      </li>
    </ul>
    <div
      v-if="notifications.items.length"
      class="flex shrink-0 justify-end border-t border-zinc-800 px-3 py-1.5"
    >
      <button
        class="flex items-center gap-1 text-[10px] text-zinc-500 transition-colors hover:text-zinc-300"
        title="Clear all notifications"
        @click="notifications.clear()"
      >
        <Trash2 class="h-3 w-3" /> clear all
      </button>
    </div>
  </DrawerShell>
</template>
