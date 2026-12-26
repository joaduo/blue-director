<script setup lang="ts">
import { computed, nextTick, onMounted, ref, watch, type Component } from 'vue'
import {
  AtSign,
  AudioLines,
  Check,
  Expand,
  FileText,
  Folder,
  Hand,
  Keyboard,
  ListPlus,
  Mic,
  SendHorizonal,
  Settings2,
  Shrink,
  Square,
  Volume2,
  VolumeX,
  X,
} from 'lucide-vue-next'
import IconButton from '../ui/IconButton.vue'
import MentionPopup from './MentionPopup.vue'
import MicButton from './MicButton.vue'
import PttControls from './PttControls.vue'
import QueueIndicator from './QueueIndicator.vue'
import { useChatStore } from '../../stores/chat'
import { useConversationsStore } from '../../stores/conversations'
import { secretaryDraftKey, useDraftsStore } from '../../stores/drafts'
import { useMentionsStore } from '../../stores/mentions'
import { useSettingsStore } from '../../stores/settings'
import { useTakeStore } from '../../stores/take'
import { useUiStore } from '../../stores/ui'
import { useSpeech } from '../../composables/useSpeech'
import { useTurn } from '../../composables/useTurn'
import { mentionLabel, type FileMention } from '../../types'

const chat = useChatStore()
const settings = useSettingsStore()
const ui = useUiStore()
const speech = useSpeech()
const { sendAndMaybeSpeak } = useTurn()
const convs = useConversationsStore()
const drafts = useDraftsStore()
const take = useTakeStore()
const mentions = useMentionsStore()
/** Dictation take in flight — send stays enabled and finishes it. */
const micRecording = take.rec.recording
const mic = ref<InstanceType<typeof MicButton> | null>(null)
/** Draft of the current conversation — each conversation keeps its
 * own (localStorage-backed), restored when switching back. */
const draftKey = computed(() => secretaryDraftKey(convs.current?.ref))
const draft = computed({
  get: () => drafts.get(draftKey.value),
  set: (v: string) => drafts.set(draftKey.value, v),
})
/** A turn is running in this conversation — a send now is queued. */
const busy = computed(() => chat.sending || chat.externalThinking)
const input = ref<HTMLTextAreaElement | null>(null)

/** Current conversation ref — keys the mention scope + chips. */
const convRef = computed(() => convs.current?.ref ?? null)
/** Mention chips pending on this conversation's draft. */
const mentionChips = computed(() => mentions.chipsFor(convRef.value))

/** `@`-flow state: the index of the live `@` in the draft (null =
 * mention mode off) and the filter text typed after it. */
const mentionAt = ref<number | null>(null)
const mentionQuery = ref('')
const pop = ref<InstanceType<typeof MentionPopup> | null>(null)

/** Mention mode lives only while the caret stays adjacent to the `@`:
 * the chars between it and the caret are the filter — a space (or the
 * caret moving anywhere else) leaves a plain `@` so emails/handles
 * still type. Returns the live query, or null when closed. */
function mentionState(): number | null {
  const el = input.value
  const at = mentionAt.value
  if (!el || at == null) return null
  const caret = el.selectionStart ?? el.value.length
  const query = el.value.slice(at + 1, caret)
  if (
    el.value[at] !== '@' ||
    caret <= at ||
    caret !== el.selectionEnd ||
    /\s/.test(query)
  ) {
    return null
  }
  return caret
}

function closeMention() {
  mentionAt.value = null
  mentionQuery.value = ''
}

/** Track the `@` region on every edit — opens when one is typed,
 * refreshes the query while the caret stays adjacent, drops out
 * otherwise. */
function trackMention() {
  const el = input.value
  if (!el) {
    closeMention()
    return
  }
  const caret = el.selectionStart ?? el.value.length
  if (mentionAt.value == null) {
    if (el.value[caret - 1] === '@' && caret === el.selectionEnd) {
      mentionAt.value = caret - 1
      mentionQuery.value = ''
    }
    return
  }
  if (mentionState() == null) {
    closeMention()
    return
  }
  mentionQuery.value = el.value.slice(mentionAt.value + 1, caret)
}

/** A scope level advanced (project or dir picked in the popup):
 * collapse the typed `@query` back to the bare `@` so further typing
 * filters the next level — and refocus the textarea (the popup then
 * moves focus to the field that owns the query, when there is one). */
function onMentionAdvance() {
  const el = input.value
  const at = mentionAt.value
  mentionQuery.value = ''
  if (!el || at == null) return
  const caret = el.selectionStart ?? el.value.length
  draft.value = el.value.slice(0, at + 1) + el.value.slice(caret)
  void nextTick(() => {
    el.focus()
    el.setSelectionRange(at + 1, at + 1)
    drafts.setCaret(draftKey.value, at + 1)
  })
}

/** Escape inside the popup: close the mention and hand focus back to
 * the textarea — the popup field that had focus is unmounting. */
function onMentionClose() {
  closeMention()
  void nextTick(() => input.value?.focus())
}

/** A file/plan was picked — chip it and clear the `@query` text. */
function onMentionPick(m: FileMention) {
  const el = input.value
  const at = mentionAt.value
  if (el && at != null) {
    const caret = el.selectionStart ?? el.value.length
    draft.value = el.value.slice(0, at) + el.value.slice(caret)
    void nextTick(() => {
      el.focus()
      el.setSelectionRange(at, at)
      drafts.setCaret(draftKey.value, at)
      autosize()
    })
  }
  mentions.addChip(convRef.value, m)
  closeMention()
  mentions.settle(convRef.value)
}

function removeMentionChip(i: number) {
  mentions.removeChip(convRef.value, i)
}

const optionsOpen = ref(false)

/** Gear-menu rows: icon, label, tooltip and the settings flag they
 * flip. New composer options slot in here. */
const composerOptions = computed(() => {
  const opts: {
    icon: () => Component
    label: string
    tip: string
    get: () => boolean
    set: (v: boolean) => void
  }[] = [
    {
      icon: () => SendHorizonal,
      label: 'Auto-send after transcribe',
      tip: 'Send the transcript as soon as dictation ends instead of inserting it',
      get: () => settings.autoSendMic,
      set: (v) => (settings.autoSendMic = v),
    },
    {
      icon: () => Hand,
      label: 'Hands-free',
      tip: 'Hands-free loop — the mic reopens by itself after each reply (voice modes only)',
      get: () => settings.handsFree,
      set: (v) => (settings.handsFree = v),
    },
  ]
  if (speech.supported) {
    opts.push(
      {
        // The same speaker pair as the voice-mode badge: slashed
        // when this client stays quiet, open when it reads replies.
        icon: () => (settings.muted ? VolumeX : Volume2),
        label: 'Mute',
        tip: 'Mute this client — it never reads replies aloud, whatever the turn or who asked for speech',
        get: () => settings.muted,
        set: (v) => (settings.muted = v),
      },
      {
        icon: () => Volume2,
        label: 'Only read the last message of each turn',
        tip: 'Speak only the turn\'s last message — off reads each message as it lands',
        get: () => settings.speakLastOnly,
        set: (v) => (settings.speakLastOnly = v),
      }
    )
  }
  return opts
})

/** The input-mode cycle — a single toggle walks text → hybrid →
 * PTT-only → text. */
function cycleMode() {
  settings.inputMode =
    settings.inputMode === 'text'
      ? 'hybrid'
      : settings.inputMode === 'hybrid'
        ? 'ptt'
        : 'text'
}

const modeIcon = computed(() =>
  settings.inputMode === 'text'
    ? AudioLines
    : settings.inputMode === 'hybrid'
      ? Mic
      : Keyboard
)
const modeTip = computed(() => {
  switch (settings.inputMode) {
    case 'text':
      return 'Voice mode — big push-to-talk with the text field'
    case 'hybrid':
      return 'PTT-only mode — just the talk button, no text field'
    default:
      return 'Text mode — back to the keyboard composer'
  }
})

async function submit() {
  // Dictation in flight: send ends the take and lands its transcript
  // at the caret, shipping it with whatever was already typed — the
  // manual stop → insert → send flow in one tap.
  if (micRecording.value) {
    if (settings.inputMode === 'text') {
      const t = await mic.value?.stopTake()
      if (t) insertDictation(t.text.trim(), t.ref)
    } else {
      // Hybrid: the open take is a PTT take — the send button ends it
      // like a tap on the talk button (routed by the active mode).
      await take.finishTake()
    }
  }
  const text = draft.value.trim()
  if (!text && !mentions.chipsFor(convRef.value).length) return
  if (chat.modeConflict) {
    ui.toast(
      'Store era conflict — fix the conversations directory manually',
      'error'
    )
    return
  }
  const ms = mentions.takeChips(convRef.value)
  closeMention()
  draft.value = ''
  await nextTick()
  autosize()
  await sendAndMaybeSpeak(
    text || mentions.hintText(ms),
    'web',
    false,
    undefined,
    ms
  )
}

// Switching conversations swaps the draft — bank the outgoing
// draft's caret under its own key (pre-flush: the textarea still
// shows the old conversation), then refit + restore the incoming
// draft's virtual cursor.
watch(draftKey, (_key, old) => {
  const el = input.value
  if (el && old) {
    drafts.setCaret(old, el.selectionStart ?? el.value.length)
  }
  void nextTick(() => {
    autosize()
    restoreCaret()
  })
})
onMounted(() =>
  nextTick(() => {
    autosize()
    restoreCaret()
  })
)

/** Track the caret as it moves so the stored offset stays fresh for
 * off-screen dictation inserts and for the restore on switch-back. */
function saveCaret() {
  const el = input.value
  if (el) {
    drafts.setCaret(draftKey.value, el.selectionStart ?? el.value.length)
    // A caret hop out of the `@` region exits mention mode — the `@`
    // stays a literal character.
    if (mentionAt.value != null && mentionState() == null) closeMention()
    else if (mentionAt.value != null) {
      mentionQuery.value = el.value.slice(
        mentionAt.value + 1,
        el.selectionStart
      )
    }
  }
}

function restoreCaret() {
  const el = input.value
  const pos = drafts.getCaret(draftKey.value)
  if (!el || pos == null) return
  const at = Math.min(pos, el.value.length)
  el.setSelectionRange(at, at)
}

// Cross-mode dictation: a take that ended in text mode via a path
// that isn't the composer's own (a voice→text switch mid-take, a
// hardware-button release) leaves its transcript in the take store —
// insert each at the caret like dictation ended from MicButton. The
// mount drain catches transcripts produced while we were unmounted.
watch(
  () => take.pendingDictation.length,
  () => {
    for (const t of take.consumeDictation())
      insertDictation(t.text.trim(), t.ref)
  }
)
onMounted(() => {
  for (const t of take.consumeDictation())
    insertDictation(t.text.trim(), t.ref)
})

function onKeydown(e: KeyboardEvent) {
  // The mention popup owns arrows/tab/esc (and Enter with candidates)
  // while the `@` flow is live.
  if (mentionAt.value != null && pop.value?.onKey(e)) return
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

function onTranscript(text: string, ref: string | null) {
  if (settings.autoSendMic) {
    void sendAndMaybeSpeak(text, 'web-mic', false, ref)
  } else {
    insertDictation(text.trim(), ref)
  }
}

/** A dictation transcript lands in the draft of the conversation the
 * take was pinned to — usually the one on screen (caret insert), but
 * a switch while the upload was in flight writes the other
 * conversation's stored draft instead of leaking into this one. */
function insertDictation(text: string, ref: string | null) {
  if (!text) return
  const key = secretaryDraftKey(ref)
  if (key === draftKey.value) {
    insertAtCursor(text)
    return
  }
  // Off-screen conversation: splice at ITS stored caret — the
  // virtual cursor — not at the end of the draft.
  const cur = drafts.get(key)
  const at = Math.min(drafts.getCaret(key) ?? cur.length, cur.length)
  const r = spliceDraft(cur, at, at, text)
  drafts.set(key, r.value)
  drafts.setCaret(key, r.caret)
  if (ref) ui.toast(`Dictation saved to “${convs.titleOf(ref)}”`, 'success')
}

/** Splice `text` into `base` replacing [start,end), adding a
 * separating space on either side when it would glue words together.
 * Returns the new text and the caret offset after the insert. */
function spliceDraft(base: string, start: number, end: number, text: string) {
  const before = base.slice(0, start)
  const after = base.slice(end)
  const lead = before && !/\s$/.test(before) ? ' ' : ''
  const trail = after && !/^\s/.test(after) ? ' ' : ''
  const inserted = lead + text + trail
  return {
    value: before + inserted + after,
    caret: before.length + lead.length + text.length,
  }
}

/** Insert a transcript at the caret (replacing any selection) so
 * dictation appends to what's already typed. */
function insertAtCursor(text: string) {
  if (!text) return
  const el = input.value
  const cur = draft.value
  const start = el?.selectionStart ?? cur.length
  const end = el?.selectionEnd ?? cur.length
  const r = spliceDraft(cur, start, end, text)
  draft.value = r.value
  const caret = r.caret
  nextTick(() => {
    autosize()
    if (!el) return
    el.focus()
    el.setSelectionRange(caret, caret)
    drafts.setCaret(draftKey.value, caret)
  })
}
</script>

<template>
  <div class="border-t border-zinc-800 bg-zinc-950/80 px-2 py-2">
    <div class="flex w-full flex-wrap-reverse items-end gap-2">
      <div class="relative">
        <IconButton
          tip="Composer options — auto-send, hands-free, mute"
          :active="optionsOpen"
          @click="optionsOpen = !optionsOpen"
        >
          <Settings2 class="h-4 w-4" />
        </IconButton>
        <template v-if="optionsOpen">
          <div class="fixed inset-0 z-40" @click="optionsOpen = false" />
          <div
            class="absolute bottom-full left-0 z-50 mb-1 min-w-52 rounded-md border border-zinc-700 bg-zinc-900 py-1 shadow-xl"
          >
            <button
              v-for="o in composerOptions"
              :key="o.label"
              class="flex w-full items-center gap-2 px-3 py-1.5 text-left text-xs text-zinc-200 hover:bg-zinc-800"
              :title="o.tip"
              @click="o.set(!o.get())"
            >
              <component
                :is="o.icon()"
                class="h-3.5 w-3.5 shrink-0 text-zinc-400"
              />
              <Check
                class="h-3.5 w-3.5 shrink-0"
                :class="o.get() ? 'text-sky-400' : 'invisible'"
              />
              {{ o.label }}
            </button>
          </div>
        </template>
      </div>
      <IconButton :tip="modeTip" @click="cycleMode">
        <component :is="modeIcon" class="h-4 w-4" />
      </IconButton>

      <template v-if="settings.inputMode !== 'ptt'">
        <div class="relative min-w-24 flex-1">
          <!-- mention chips pending on this draft -->
          <div
            v-if="mentionChips.length"
            class="mb-1 flex flex-wrap items-center gap-1"
            data-testid="mention-chips"
          >
            <span
              v-for="(m, i) in mentionChips"
              :key="i"
              class="inline-flex items-center gap-1 rounded-md border border-sky-500/30 bg-sky-500/10 px-1.5 py-0.5 font-mono text-[10px] text-sky-300"
            >
              <component
                :is="
                  m.path.endsWith('/')
                    ? Folder
                    : m.kind === 'plan'
                      ? FileText
                      : AtSign
                "
                class="h-3 w-3 shrink-0"
              />
              {{ mentionLabel(m) }}
              <button
                class="rounded text-sky-400/60 transition-colors hover:text-sky-200"
                :title="`Remove mention ${mentionLabel(m)}`"
                @click="removeMentionChip(i)"
              >
                <X class="h-3 w-3" />
              </button>
            </span>
          </div>
          <MentionPopup
            v-if="mentionAt != null"
            ref="pop"
            :conv-ref="convRef"
            :query="mentionQuery"
            @pick="onMentionPick"
            @advance="onMentionAdvance"
            @close="onMentionClose"
          />
          <textarea
            ref="input"
            v-model="draft"
            rows="1"
            :placeholder="
              chat.modeConflict
                ? 'Store era conflict — fix the conversations directory by hand'
                : 'Message the secretary…'
            "
            class="max-h-36 w-full resize-none rounded-lg border border-zinc-800 bg-zinc-900 px-3 py-2 text-sm text-zinc-100 outline-none placeholder:text-zinc-600 focus:border-sky-500/50"
            @keydown="onKeydown"
            @input="
              autosize();
              trackMention()
            "
            @select="saveCaret"
          />
        </div>
        <QueueIndicator />
        <PttControls v-if="settings.inputMode === 'hybrid'" />
        <template v-else>
          <IconButton
            v-if="busy"
            tip="Interrupt turn — stops the secretary's in-flight turn"
            @click="chat.interrupt()"
          >
            <Square class="h-4 w-4 text-red-400" />
          </IconButton>
          <MicButton
            ref="mic"
            @transcript="onTranscript"
            @silence="
              ui.toast('Silence — nothing sent')
            "
          />
        </template>
        <IconButton
          v-if="!busy || draft.trim() || micRecording"
          :tip="
            busy
              ? 'Queue (Enter) — sent when the running turn finishes'
              : 'Send (Enter) — Shift+Enter for newline'
          "
          :disabled="!draft.trim() && !micRecording"
          @click="submit"
        >
          <component
            :is="busy ? ListPlus : SendHorizonal"
            class="h-4 w-4"
          />
        </IconButton>
      </template>
      <template v-else>
        <QueueIndicator />
        <PttControls :size="settings.pttSize" />
        <IconButton
          tip="Compact talk button — single-row push-to-talk"
          :active="settings.pttSize === 'small'"
          @click="settings.pttSize = 'small'"
        >
          <Shrink class="h-4 w-4" />
        </IconButton>
        <IconButton
          tip="Large talk button — big push-to-talk"
          :active="settings.pttSize === 'large'"
          @click="settings.pttSize = 'large'"
        >
          <Expand class="h-4 w-4" />
        </IconButton>
      </template>
    </div>
  </div>
</template>
