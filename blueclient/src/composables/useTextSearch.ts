import { computed, nextTick, ref, watch } from 'vue'

export interface SearchHit {
  /** Key on the rendered row's data-search-key attribute. */
  key: string
  /** Char offset of this occurrence inside the row's searchable text. */
  start: number
}

/** In-conversation search over the loaded rows: every occurrence of
 * the query, in document order, plus the prev/next cursor. Scrolling
 * only happens on explicit navigation — hits shifting under a live
 * stream just renumber, they don't yank the view. */
export function useTextSearch(
  items: () => { key: string; text: string }[],
  scrollTo: (key: string) => void
) {
  const query = ref('')
  const index = ref(0)

  const hits = computed<SearchHit[]>(() => {
    const q = query.value.trim().toLowerCase()
    if (!q) return []
    const out: SearchHit[] = []
    for (const it of items()) {
      const lower = it.text.toLowerCase()
      let i = lower.indexOf(q)
      while (i >= 0) {
        out.push({ key: it.key, start: i })
        i = lower.indexOf(q, i + q.length)
      }
    }
    return out
  })

  const active = computed<SearchHit | null>(
    () => hits.value[index.value] ?? null
  )

  function scrollToActive() {
    const a = active.value
    if (a) void nextTick(() => scrollTo(a.key))
  }

  // Typing a new query jumps to the first match — the classic
  // find-bar contract. Streaming rows only clamp the cursor.
  watch(query, () => {
    index.value = 0
    scrollToActive()
  })
  watch(hits, (h) => {
    index.value = Math.min(index.value, Math.max(0, h.length - 1))
  })

  function next() {
    if (!hits.value.length) return
    index.value = (index.value + 1) % hits.value.length
    scrollToActive()
  }
  function prev() {
    if (!hits.value.length) return
    index.value =
      index.value <= 0 ? hits.value.length - 1 : index.value - 1
    scrollToActive()
  }
  /** Bar just opened — jump to the first match if the query lives on. */
  function open() {
    index.value = 0
    scrollToActive()
  }
  /** Bar closed — clear the query so the highlights drop. */
  function close() {
    query.value = ''
    index.value = 0
  }

  return { query, index, hits, active, next, prev, open, close }
}
