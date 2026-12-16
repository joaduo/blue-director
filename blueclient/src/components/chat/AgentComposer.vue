<script setup lang="ts">
import { computed, nextTick, onMounted, ref } from 'vue'
import { SendHorizonal } from 'lucide-vue-next'
import IconButton from '../ui/IconButton.vue'
import MicButton from './MicButton.vue'
import { useAgentChatsStore } from '../../stores/agentChats'
import { agentDraftKey, useDraftsStore } from '../../stores/drafts'
import { useSettingsStore } from '../../stores/settings'
import { useUiStore } from '../../stores/ui'
import type { AgentChat } from '../../stores/agentChats'

const props = defineProps<{ chat: AgentChat }>()

const chats = useAgentChatsStore()
const settings = useSettingsStore()
const ui = useUiStore()
const drafts = useDraftsStore()
/** Per-agent-chat draft (localStorage-backed, keyed by blue_id). */
const draft = computed({
  get: () => drafts.get(agentDraftKey(props.chat.blueId)),
  set: (v: string) => drafts.set(agentDraftKey(props.chat.blueId), v),
})
const input = ref<HTMLTextAreaElement | null>(null)

async function submit() {
  const text = draft.value.trim()
  if (!text) return
  draft.value = ''
  await nextTick()
  autosize()
  await chats.send(props.chat, text)
}

// A restored draft may span several lines.
onMounted(() => nextTick(autosize))

function onKeydown(e: KeyboardEvent) {
  if (e.key === 'Enter' && !e.shiftKey) {
    e.preventDefault()
    submit()
  }
}

function autosize() {
  const el = input.value
  if (el) {
    el.style.height = 'auto'
    el.style.height = `${Math.min(el.scrollHeight, 140)}px`
  }
}

function onTranscript(text: string) {
  if (settings.autoSendMic) {
    void chats.send(props.chat, text)
  } else {
    draft.value = text
    nextTick(autosize)
    input.value?.focus()
  }
}
</script>

<template>
  <div class="border-t border-zinc-800 bg-zinc-950/80 px-2 py-3">
    <div class="flex w-full items-end gap-2">
      <MicButton
        @transcript="onTranscript"
        @silence="ui.toast('Silence — nothing sent', 'info')"
      />
      <textarea
        ref="input"
        v-model="draft"
        rows="1"
        placeholder="Message the agent…"
        class="max-h-36 flex-1 resize-none rounded-lg border border-zinc-800 bg-zinc-900 px-3 py-2 text-sm text-zinc-100 outline-none placeholder:text-zinc-600 focus:border-sky-500/50"
        @keydown="onKeydown"
        @input="autosize"
      />
      <IconButton
        tip="Send (Enter) — Shift+Enter for newline"
        :disabled="!draft.trim() || chat.sending"
        @click="submit"
      >
        <SendHorizonal class="h-4 w-4" />
      </IconButton>
    </div>
  </div>
</template>
