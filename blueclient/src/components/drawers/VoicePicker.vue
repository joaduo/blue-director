<script setup lang="ts">
import { computed, ref } from 'vue'
import { Check, ChevronRight, Play, Search } from 'lucide-vue-next'
import IconButton from '../ui/IconButton.vue'
import { useSettingsStore } from '../../stores/settings'
import { useSpeech } from '../../composables/useSpeech'

const speech = useSpeech()
const settings = useSettingsStore()
const query = ref('')
/** The voice list stays collapsed by default — phones report ~90
 * voices, so the grouped list only renders on demand. */
const expanded = ref(false)

const langNames = safeDisplayNames('language')
const regionNames = safeDisplayNames('region')

/** Android voices report Java-locale tags (`es_US`,
 * `bs_BA_#Cyrl`) instead of BCP-47 — `Intl.DisplayNames.of()`
 * throws a RangeError on them. Normalize to `es-US` /
 * `bs-BA-Cyrl` before lookup and grouping. */
function normalizeLang(tag: string): string {
  return tag.replace(/_/g, '-').replace(/-#([A-Za-z]+)/, '-$1')
}

/** A voice's locale tag reduced to its language code — the
 * per-language map's key (and its row's group). */
const langCode = (tag: string) => normalizeLang(tag).split('-')[0]

function safeDisplayNames(type: 'language' | 'region') {
  try {
    return new Intl.DisplayNames(['en'], { type })
  } catch {
    return null
  }
}

/** One bad tag must never throw inside the render path — fall back
 * to something printable. */
function tryOf(
  names: Intl.DisplayNames | null,
  code: string,
  fallback: string
): string {
  try {
    return names?.of(code) ?? fallback
  } catch {
    return fallback
  }
}

function langLabel(code: string): string {
  return tryOf(langNames, code, code)
}

/** A voice row's locale qualifier — `es-US` → "United States". */
function regionLabel(tag: string): string | null {
  const r = normalizeLang(tag).split('-')[1]
  return r ? tryOf(regionNames, r.toUpperCase(), r) : null
}

/** Collapsed-header summary: the picks in effect — map entries
 * (`es: Name`), the unmigrated legacy pick, else nothing (Auto). */
const summary = computed(() => {
  const entries = Object.entries(settings.voiceMap)
  if (!entries.length) {
    const legacy = speech.voices.value.find(
      (v) => v.voiceURI === settings.voiceURI
    )
    return legacy ? `${langCode(legacy.lang)}: ${legacy.name}` : null
  }
  return entries
    .map(([code, uri]) => {
      const name =
        speech.voices.value.find((v) => v.voiceURI === uri)?.name ?? uri
      return `${code}: ${name}`
    })
    .join(' · ')
})

interface Group {
  code: string
  label: string
  voices: SpeechSynthesisVoice[]
}

const groups = computed<Group[]>(() => {
  const q = query.value.trim().toLowerCase()
  const rows = [...speech.voices.value]
    .map((v) => ({ v, code: langCode(v.lang), tag: normalizeLang(v.lang) }))
    .sort(
      (a, b) =>
        a.code.localeCompare(b.code) ||
        a.tag.localeCompare(b.tag) ||
        a.v.name.localeCompare(b.v.name)
    )
    .filter(
      ({ v, code, tag }) =>
        !q ||
        v.name.toLowerCase().includes(q) ||
        code.toLowerCase().includes(q) ||
        tag.toLowerCase().includes(q) ||
        langLabel(code).toLowerCase().includes(q)
    )
  const out: Group[] = []
  for (const { v, code } of rows) {
    let g = out[out.length - 1]
    if (!g || g.code !== code) {
      g = { code, label: langLabel(code), voices: [] }
      out.push(g)
    }
    g.voices.push(v)
  }
  return out
})

function select(code: string, v: SpeechSynthesisVoice | null) {
  settings.setVoiceFor(code, v?.voiceURI ?? null)
}
</script>

<template>
  <button
    class="flex w-full items-center gap-2 border-b border-zinc-800/60 px-3 py-2 text-left text-sm hover:bg-zinc-800/50"
    :title="
      expanded
        ? 'Collapse the voice list'
        : 'Change voices — expand the searchable, per-language list'
    "
    @click="expanded = !expanded"
  >
    <ChevronRight
      class="h-3.5 w-3.5 shrink-0 text-zinc-500 transition-transform"
      :class="expanded ? 'rotate-90' : ''"
    />
    <span class="min-w-0 flex-1 truncate text-zinc-200">{{
      summary ?? 'Auto'
    }}</span>
    <span
      v-if="!summary"
      class="shrink-0 text-[10px] text-zinc-500"
      >match reply language</span
    >
  </button>

  <template v-if="expanded">
    <div class="border-b border-zinc-800 px-3 py-2">
      <div class="relative">
        <Search
          class="pointer-events-none absolute left-2 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-zinc-500"
        />
        <input
          v-model="query"
          placeholder="Search voices or languages…"
          class="w-full rounded-md border border-zinc-800 bg-zinc-950 py-1.5 pl-7 pr-2 text-xs text-zinc-200 outline-none placeholder:text-zinc-600 focus:border-sky-500/50"
        />
      </div>
      <p class="mt-1.5 text-[10px] leading-snug text-zinc-600">
        Each reply speaks in its detected language's voice — Automatic
        picks the best offline one. A pick for the device language
        also sets the STT hint for the mic.
      </p>
    </div>

    <div
      v-if="!speech.supported"
      class="px-3 py-6 text-center text-xs text-zinc-600"
    >
      Speech synthesis not supported in this browser.
    </div>
    <div
      v-else-if="!speech.voices.value.length"
      class="px-3 py-6 text-center text-xs text-zinc-600"
    >
      No voices available.
    </div>
    <div
      v-else-if="!groups.length"
      class="px-3 py-6 text-center text-xs text-zinc-600"
    >
      No matches.
    </div>

    <div v-for="g in groups" :key="g.code">
      <div
        class="flex items-baseline gap-2 border-b border-zinc-800/60 bg-zinc-900 px-3 py-1.5"
      >
        <span class="font-mono text-[11px] text-sky-400">{{
          g.code
        }}</span>
        <span class="truncate text-[10px] text-zinc-500">{{
          g.label
        }}</span>
      </div>
      <div
        class="group flex w-full cursor-pointer items-center gap-2 border-b border-zinc-800/40 px-3 py-1.5 text-left hover:bg-zinc-800/50"
        @click="select(g.code, null)"
      >
        <Check
          class="h-3.5 w-3.5 shrink-0"
          :class="
            settings.voiceMap[g.code] === undefined
              ? 'text-sky-400'
              : 'invisible'
          "
        />
        <span class="min-w-0 flex-1 truncate text-sm text-zinc-200"
          >Automatic</span
        >
        <span class="shrink-0 truncate text-[10px] text-zinc-500">{{
          speech.pickVoice(g.code)?.name ?? 'engine default'
        }}</span>
      </div>
      <div
        v-for="v in g.voices"
        :key="v.voiceURI"
        class="group flex w-full cursor-pointer items-center gap-2 border-b border-zinc-800/40 px-3 py-1.5 text-left hover:bg-zinc-800/50"
        @click="select(g.code, v)"
      >
        <Check
          class="h-3.5 w-3.5 shrink-0"
          :class="
            settings.voiceMap[g.code] === v.voiceURI
              ? 'text-sky-400'
              : 'invisible'
          "
        />
        <span class="min-w-0 flex-1 truncate text-sm text-zinc-200">{{
          v.name
        }}</span>
        <span
          class="shrink-0 font-mono text-[10px] text-zinc-500"
          :title="regionLabel(v.lang) ?? undefined"
          >{{ normalizeLang(v.lang) }}</span
        >
        <span
          class="h-1.5 w-1.5 shrink-0 rounded-full"
          :class="v.localService ? 'bg-emerald-500' : 'bg-zinc-600'"
          :title="
            v.localService
              ? 'Local voice — works offline'
              : 'Network voice'
          "
        />
        <IconButton
          tip="Preview voice"
          class="shrink-0 reveal-on-hover"
          @click.stop="speech.preview(v)"
        >
          <Play class="h-3.5 w-3.5" />
        </IconButton>
      </div>
    </div>
  </template>
</template>
