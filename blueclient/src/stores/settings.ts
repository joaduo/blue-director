import { defineStore } from 'pinia'
import { computed, ref, watch } from 'vue'
import { resumeHandsFree } from '../services/handsFreePause'
import { storage, storageKeys } from '../services/storage'

const KEY = storageKeys.settings

/** Composer input layouts, cycled by the mode toggle: text = field
 * plus dictation mic; hybrid = field plus push-to-talk; ptt = the
 * talk button alone (small/large via `pttSize`). */
export type InputMode = 'text' | 'hybrid' | 'ptt'
const INPUT_MODES: InputMode[] = ['text', 'hybrid', 'ptt']

interface Settings {
  autoSendMic: boolean
  /** Persisted inverse of the client mute (`muted` below): false =
   * this client never plays reply audio, true = unmuted. The key
   * name predates the reframe and stays for storage stability. */
  autoSpeak: boolean
  /** true = only the turn's last agent message is read; false =
   * every reply message is spoken as it lands. */
  speakLastOnly: boolean
  /** Legacy single-voice pick — superseded by `voiceMap`; kept only
   * as a global fallback until it can migrate under its language. */
  voiceURI: string | null
  /** Per-language voice picks (ISO 639-1 → voiceURI): a reply's
   * detected language selects its mapped voice; unmapped languages
   * auto-match (offline voices preferred). Absent in older blobs. */
  voiceMap?: Record<string, string>
  /** Persisted input layout. Absent in pre-modes settings blobs —
   * the legacy `voiceMode` flag fills in (true → 'ptt'). */
  inputMode?: InputMode
  /** PTT-only button size. */
  pttSize?: 'small' | 'large'
  /** Legacy persisted flag — still read for migration and written
   * back (derived) so an older client version reading the same
   * localStorage sees a coherent value. */
  voiceMode?: boolean
  handsFree: boolean
  vad: boolean
  vadSilenceMs: number
  /** RMS×1000 voice threshold (5-100): takes below are pure silence
   * and never reach Whisper. */
  silenceThreshold: number
  /** speechSynthesis rate multiplier (0.5–2). */
  speechRate: number
  /** Consecutive silent takes before the hands-free loop
   * auto-pauses (0 = never). */
  autoPauseTakes: number
  /** No-voice window (ms) that discards a take under VAD. */
  noSpeechTimeoutMs: number
  /** getUserMedia deviceId for the browser mic; null = system default. */
  inputDeviceId: string | null
  /** Minutes a reply to our own turn, missed while the socket was
   * down, stays eligible to be spoken from the catch-up. */
  speechCatchupTtlMin: number
  /** Speak replies to automated turns (a dispatched agent finished,
   * the agent writing on its own) when the server picks this client. */
  speakAutomated: boolean
  /** Trim silences from takes before upload (PCM capture path). */
  trimSilences: boolean
  /** Pauses longer than this (ms) collapse to a short breath. */
  trimPauseMs: number
  /** Network saver: upload the browser's native Opus blob instead of
   * WAV. */
  compressUpload: boolean
  /** Opus bitrate (kbps) for the network saver — 16, 24 or 32. */
  uploadBitrateKbps: number
  /** STT language hint sent as `?language=` on uploads: 'none' =
   * no hint — Whisper auto-detects (default); 'tts' = the picked
   * TTS voice's language; else an explicit ISO-639-1 code. */
  sttLangHint: string
  /** Agents drawer sort criterion. */
  agentSort: 'dispatch' | 'activity' | 'name'
  /** Agents drawer sort direction — once picked it applies to
   * whichever criterion is selected; unset = each column's natural
   * order (name/dispatch oldest-or-A first, activity newest-first). */
  agentSortDir?: 'asc' | 'desc'
  /** Agents drawer: active sessions pinned above finished ones. */
  agentGroupActive: boolean
  /** Agents drawer: sessions from the same conversation stay together. */
  agentGroupConversation: boolean
  /** Agents drawer: sessions of the same agent kind stay together. */
  agentGroupAgent: boolean
  /** Conversations drawer sort criterion. */
  convSort: 'opened' | 'activity' | 'name' | 'created'
  /** Conversations drawer sort direction — once picked it applies to
   * whichever criterion is selected; unset = each column's natural
   * order (name alphabetical, the rest newest-first). */
  convSortDir?: 'asc' | 'desc'
  /** Conversations drawer: section by plan dispatch state. */
  convGroupPlans: boolean
  /** Conversations drawer: section by project filing (multi-project
   * conversations repeat under each). */
  convGroupProjects: boolean
  /** ref → ms epoch the conversation last became current — drives
   * the 'opened' sort; only a real switch stamps it. */
  convOpenedAt: Record<string, number>
  /** Bookmarks drawer sort criterion. */
  bookmarkSort: 'date' | 'conversation' | 'text'
  /** Bookmarks drawer sort direction — unset = each criterion's
   * natural order (date newest-first, the rest ascending). */
  bookmarkSortDir?: 'asc' | 'desc'
  /** Bookmarks drawer scope — all conversations vs the one on stage. */
  bookmarkScope: 'all' | 'conversation'
  /** Bookmarks drawer pin — true docks it as a column like the other
   * drawers; false (default) floats it above them and auto-hides it
   * after a jump. Desktop-only: below `sm` it overlays either way. */
  bookmarksPinned: boolean
  /** Drawer column widths (px) by resize key — edge-drag resize. */
  drawerWidths: Record<string, number>
  /** Plans drawer sort criterion (inside each group). */
  planSort: 'modified' | 'name'
  /** Plans drawer: section by associated project instead of by
   * conversation. */
  planGroupProjects: boolean
  /** Projects drawer: checkouts with a live agent sort first. */
  projectActiveFirst: boolean
  /** Global search: also grep secretary message bodies (slow). */
  searchDeepConversations: boolean
  /** Global search: also grep agent session journals (slow). */
  searchDeepAgents: boolean
  /** Agent chat placement: true = the chat owns the whole stage
   * (classic mode); false/default = it sits as a column beside the
   * secretary stage. Toggled by the header's expand/dock buttons. */
  agentChatStage: boolean
}

export const useSettingsStore = defineStore('settings', () => {
  const saved = storage.getJson<Partial<Settings>>(KEY) ?? {}

  const autoSendMic = ref(saved.autoSendMic ?? false)
  const autoSpeak = ref(saved.autoSpeak ?? false)
  /** Client-wide mute: while on, this client produces no reply
   * audio — own turns, voice-mode takes, remote-button takes and
   * foreign-sourced turns assigned to it alike. Muted is the
   * default (a fresh `autoSpeak` is false). */
  const muted = computed({
    get: () => !autoSpeak.value,
    set: (v: boolean) => (autoSpeak.value = !v),
  })
  const speakLastOnly = ref(saved.speakLastOnly ?? true)
  const voiceURI = ref<string | null>(saved.voiceURI ?? null)
  const voiceMap = ref<Record<string, string>>(saved.voiceMap ?? {})
  const inputMode = ref<InputMode>(
    saved.inputMode && INPUT_MODES.includes(saved.inputMode)
      ? saved.inputMode
      : saved.voiceMode
        ? 'ptt'
        : 'text'
  )
  /** Legacy boolean view of the layout: true = a voice-capable mode
   * (hybrid or PTT-only). Writes map onto ptt/text. */
  const voiceMode = computed<boolean>({
    get: () => inputMode.value !== 'text',
    set: (v) => (inputMode.value = v ? 'ptt' : 'text'),
  })
  const pttSize = ref<'small' | 'large'>(saved.pttSize ?? 'small')
  const handsFree = ref(saved.handsFree ?? false)
  const vad = ref(saved.vad ?? false)
  const vadSilenceMs = ref(saved.vadSilenceMs ?? 1200)
  const silenceThreshold = ref(saved.silenceThreshold ?? 20)
  const speechRate = ref(saved.speechRate ?? 1)
  const autoPauseTakes = ref(saved.autoPauseTakes ?? 3)
  const noSpeechTimeoutMs = ref(saved.noSpeechTimeoutMs ?? 8000)
  const inputDeviceId = ref<string | null>(saved.inputDeviceId ?? null)
  const speechCatchupTtlMin = ref(saved.speechCatchupTtlMin ?? 10)
  const speakAutomated = ref(saved.speakAutomated ?? true)
  const trimSilences = ref(saved.trimSilences ?? true)
  const trimPauseMs = ref(saved.trimPauseMs ?? 1000)
  const compressUpload = ref(saved.compressUpload ?? false)
  const uploadBitrateKbps = ref(saved.uploadBitrateKbps ?? 24)
  const sttLangHint = ref(saved.sttLangHint ?? 'none')
  const agentSort = ref<'dispatch' | 'activity' | 'name'>(
    saved.agentSort ?? 'dispatch'
  )
  const agentSortDir = ref<'asc' | 'desc' | undefined>(saved.agentSortDir)
  const agentGroupActive = ref(saved.agentGroupActive ?? true)
  const agentGroupConversation = ref(saved.agentGroupConversation ?? true)
  const agentGroupAgent = ref(saved.agentGroupAgent ?? true)
  const convSort = ref<'opened' | 'activity' | 'name' | 'created'>(
    saved.convSort ?? 'opened'
  )
  const convSortDir = ref<'asc' | 'desc' | undefined>(saved.convSortDir)
  const convGroupPlans = ref(saved.convGroupPlans ?? false)
  const convGroupProjects = ref(saved.convGroupProjects ?? false)
  const convOpenedAt = ref<Record<string, number>>(
    saved.convOpenedAt ?? {}
  )
  const bookmarkSort = ref<'date' | 'conversation' | 'text'>(
    saved.bookmarkSort ?? 'date'
  )
  const bookmarkSortDir = ref<'asc' | 'desc' | undefined>(
    saved.bookmarkSortDir
  )
  const bookmarkScope = ref<'all' | 'conversation'>(
    saved.bookmarkScope ?? 'all'
  )
  const bookmarksPinned = ref(saved.bookmarksPinned ?? false)
  const drawerWidths = ref<Record<string, number>>(
    saved.drawerWidths ?? {}
  )
  const planSort = ref<'modified' | 'name'>(saved.planSort ?? 'modified')
  const planGroupProjects = ref(saved.planGroupProjects ?? false)
  const projectActiveFirst = ref(saved.projectActiveFirst ?? false)
  const searchDeepConversations = ref(
    saved.searchDeepConversations ?? false
  )
  const searchDeepAgents = ref(saved.searchDeepAgents ?? false)
  const agentChatStage = ref(saved.agentChatStage ?? false)

  /** Pick the voice for a reply language — null resets it to
   * Automatic (offline-first matching). */
  function setVoiceFor(lang: string, uri: string | null) {
    const next = { ...voiceMap.value }
    if (uri == null) delete next[lang]
    else next[lang] = uri
    voiceMap.value = next
    // The map is authoritative once touched — a legacy pick that
    // never migrated must not shadow the other languages.
    voiceURI.value = null
  }

  /** Stamp `ref` as just-opened — called when a conversation lands
   * on stage, so 'opened' order only moves on real switches. */
  function markOpened(ref: string) {
    convOpenedAt.value = { ...convOpenedAt.value, [ref]: Date.now() }
  }

  watch(
    [
      autoSendMic,
      autoSpeak,
      speakLastOnly,
      voiceURI,
      voiceMap,
      inputMode,
      pttSize,
      handsFree,
      vad,
      vadSilenceMs,
      silenceThreshold,
      speechRate,
      autoPauseTakes,
      noSpeechTimeoutMs,
      inputDeviceId,
      speechCatchupTtlMin,
      speakAutomated,
      trimSilences,
      trimPauseMs,
      compressUpload,
      uploadBitrateKbps,
      sttLangHint,
      agentSort,
      agentSortDir,
      agentGroupActive,
      agentGroupConversation,
      agentGroupAgent,
      convSort,
      convSortDir,
      convGroupPlans,
      convGroupProjects,
      convOpenedAt,
      bookmarkSort,
      bookmarkSortDir,
      bookmarkScope,
      bookmarksPinned,
      drawerWidths,
      planSort,
      planGroupProjects,
      projectActiveFirst,
      searchDeepConversations,
      searchDeepAgents,
      agentChatStage,
    ],
    () => {
      storage.setJson(KEY, {
        autoSendMic: autoSendMic.value,
        autoSpeak: autoSpeak.value,
        speakLastOnly: speakLastOnly.value,
        voiceURI: voiceURI.value,
        voiceMap: voiceMap.value,
        inputMode: inputMode.value,
        pttSize: pttSize.value,
        // Derived — kept only for older versions reading the blob.
        voiceMode: inputMode.value !== 'text',
        handsFree: handsFree.value,
        vad: vad.value,
        vadSilenceMs: vadSilenceMs.value,
        silenceThreshold: silenceThreshold.value,
        speechRate: speechRate.value,
        autoPauseTakes: autoPauseTakes.value,
        noSpeechTimeoutMs: noSpeechTimeoutMs.value,
        inputDeviceId: inputDeviceId.value,
        speechCatchupTtlMin: speechCatchupTtlMin.value,
        speakAutomated: speakAutomated.value,
        trimSilences: trimSilences.value,
        trimPauseMs: trimPauseMs.value,
        compressUpload: compressUpload.value,
        uploadBitrateKbps: uploadBitrateKbps.value,
        sttLangHint: sttLangHint.value,
        agentSort: agentSort.value,
        agentSortDir: agentSortDir.value,
        agentGroupActive: agentGroupActive.value,
        agentGroupConversation: agentGroupConversation.value,
        agentGroupAgent: agentGroupAgent.value,
        convSort: convSort.value,
        convSortDir: convSortDir.value,
        convGroupPlans: convGroupPlans.value,
        convGroupProjects: convGroupProjects.value,
        convOpenedAt: convOpenedAt.value,
        bookmarkSort: bookmarkSort.value,
        bookmarkSortDir: bookmarkSortDir.value,
        bookmarkScope: bookmarkScope.value,
        bookmarksPinned: bookmarksPinned.value,
        drawerWidths: drawerWidths.value,
        planSort: planSort.value,
        planGroupProjects: planGroupProjects.value,
        projectActiveFirst: projectActiveFirst.value,
        searchDeepConversations: searchDeepConversations.value,
        searchDeepAgents: searchDeepAgents.value,
        agentChatStage: agentChatStage.value,
      })
    }
  )

  // Switching the loop off lifts the brake too — the persisted pause
  // must never outlive the feature it pauses (stale-flag guard;
  // covers the stop-word and every toggle path).
  watch(handsFree, (on) => {
    if (!on) resumeHandsFree()
  })

  return {
    autoSendMic,
    autoSpeak,
    muted,
    speakLastOnly,
    voiceURI,
    voiceMap,
    setVoiceFor,
    inputMode,
    voiceMode,
    pttSize,
    handsFree,
    vad,
    vadSilenceMs,
    silenceThreshold,
    speechRate,
    autoPauseTakes,
    noSpeechTimeoutMs,
    inputDeviceId,
    speechCatchupTtlMin,
    speakAutomated,
    trimSilences,
    trimPauseMs,
    compressUpload,
    uploadBitrateKbps,
    sttLangHint,
    agentSort,
    agentSortDir,
    agentGroupActive,
    agentGroupConversation,
    agentGroupAgent,
    convSort,
    convSortDir,
    convGroupPlans,
    convGroupProjects,
    convOpenedAt,
    bookmarkSort,
    bookmarkSortDir,
    bookmarkScope,
    bookmarksPinned,
    drawerWidths,
    markOpened,
    planSort,
    planGroupProjects,
    projectActiveFirst,
    searchDeepConversations,
    searchDeepAgents,
    agentChatStage,
  }
})
