<script setup lang="ts">
import { computed, ref } from 'vue'
import { Check, Cpu, Lock } from 'lucide-vue-next'
import { agent as api, ApiError } from '../../services/api'
import { useChatStore } from '../../stores/chat'
import { useSecretaryFramesStore } from '../../stores/secretaryFrames'
import { useUiStore } from '../../stores/ui'
import type { AgentModelOption } from '../../types'

/** Header control for the secretary conversation's agent + model.
 * Pickable while the conversation's agent session doesn't exist yet
 * (fresh conversation: no blue_id, no journal frames); once the first
 * turn binds the session it turns into a read-only locked badge —
 * another agent/model means a new conversation. */
const frames = useSecretaryFramesStore()
const chat = useChatStore()
const ui = useUiStore()

const open = ref(false)
const busy = ref(false)
const agents = ref<string[]>(['devin', 'claude', 'echo', 'opencode'])
/** Agent whose models the menu lists (defaults to the current one). */
const browsing = ref<string | null>(null)
const models = ref<AgentModelOption[]>([])
const agentDefault = ref<string | null>(null)
const loadError = ref<string | null>(null)

const editable = computed(
  () => !frames.blueId && frames.frames.length === 0
)
const label = computed(() => {
  const a = frames.agent ?? '?'
  return frames.model ? `${a} · ${frames.model}` : a
})
const tip = computed(() => {
  const what = `Secretary agent (${frames.agent ?? 'unknown'}, model ${frames.model ?? 'default'})`
  return editable.value
    ? `${what} - pick the agent and model this conversation runs on; locked once its first turn starts`
    : `${what} - fixed for this conversation; start a new conversation to use another agent/model`
})

async function loadModels(agentName: string) {
  browsing.value = agentName
  loadError.value = null
  models.value = []
  try {
    const res = await api.secretaryModels(agentName)
    if (browsing.value !== agentName) return
    agents.value = res.agents?.length ? res.agents : agents.value
    models.value = res.models ?? []
    agentDefault.value = res.default ?? null
  } catch (e) {
    if (browsing.value === agentName) loadError.value = String(e)
  }
}

function toggle() {
  if (!editable.value) return
  open.value = !open.value
  if (open.value) void loadModels(frames.agent ?? agents.value[0])
}

async function pick(model: string | null) {
  const agentName = browsing.value ?? frames.agent
  if (!agentName || busy.value) return
  busy.value = true
  try {
    // Always the conversation shown HERE — a pinned (independent) tab
    // may show one that isn't server current.
    const ref = chat.conversationRef
    if (!ref) return
    const res = await api.setConversationAgent(ref, {
      agent: agentName,
      model,
    })
    // The server also announces it (conversation_changed for the
    // server-current one, conversation_identity otherwise); apply now
    // so the badge doesn't wait for the socket.
    frames.setBinding({
      ref: res.ref,
      blueId: frames.blueId,
      backend: frames.backend,
      agent: res.agent ?? agentName,
      model: res.model ?? null,
    })
    open.value = false
  } catch (e) {
    const d = e instanceof ApiError ? (e.detail as { message?: string }) : null
    ui.toast(d?.message ?? `Model change failed: ${e}`, 'error')
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <div v-if="frames.active" class="relative">
    <button
      :title="tip"
      class="flex items-center gap-1 rounded-md px-1.5 py-1 transition-colors"
      :class="[
        open
          ? 'bg-sky-400/10 text-sky-400'
          : editable
            ? 'text-zinc-400 hover:bg-zinc-800 hover:text-zinc-100'
            : 'cursor-default text-zinc-500',
      ]"
      @click="toggle"
    >
      <Cpu class="h-3.5 w-3.5 shrink-0" />
      <span
        class="max-w-32 truncate rounded bg-zinc-800/80 px-1 text-[9px] uppercase tracking-wide"
        >{{ label }}</span
      >
      <Lock v-if="!editable" class="h-2.5 w-2.5 shrink-0 text-zinc-600" />
    </button>
    <template v-if="open">
      <div class="fixed inset-0 z-40" @click="open = false" />
      <div
        class="absolute right-0 top-full z-50 mt-1 min-w-56 rounded-md border border-zinc-700 bg-zinc-900 py-1 shadow-xl"
      >
        <div class="flex gap-1 px-2 pb-1">
          <button
            v-for="a in agents"
            :key="a"
            class="flex-1 rounded px-2 py-1 text-[10px] uppercase tracking-wide transition-colors"
            :class="
              browsing === a
                ? 'bg-sky-400/10 text-sky-400'
                : 'text-zinc-400 hover:bg-zinc-800 hover:text-zinc-100'
            "
            :title="`List ${a} models`"
            @click="loadModels(a)"
          >
            {{ a }}
          </button>
        </div>
        <div class="border-t border-zinc-800" />
        <button
          class="flex w-full items-center gap-2 px-3 py-1.5 text-left text-xs text-zinc-200 hover:bg-zinc-800"
          :title="`Run on ${browsing}'s default model${agentDefault ? ` (${agentDefault})` : ''}`"
          :disabled="busy"
          @click="pick(null)"
        >
          <Check
            class="h-3.5 w-3.5 shrink-0"
            :class="
              browsing === frames.agent && !frames.model
                ? 'text-sky-400'
                : 'invisible'
            "
          />
          Default{{ agentDefault ? ` (${agentDefault})` : '' }}
        </button>
        <button
          v-for="m in models"
          :key="m.value"
          class="flex w-full items-center gap-2 px-3 py-1.5 text-left text-xs text-zinc-200 hover:bg-zinc-800"
          :title="`Run this conversation on ${browsing} ${m.name} (${m.value})`"
          :disabled="busy"
          @click="pick(m.value)"
        >
          <Check
            class="h-3.5 w-3.5 shrink-0"
            :class="
              browsing === frames.agent && frames.model === m.value
                ? 'text-sky-400'
                : 'invisible'
            "
          />
          <span class="truncate">{{ m.name }}</span>
        </button>
        <div v-if="loadError" class="px-3 py-1.5 text-[10px] text-red-400">
          {{ loadError }}
        </div>
      </div>
    </template>
  </div>
</template>
