/** SpeechChunker — TypeScript port of the voice server's
 * SentenceChunker. Splits a streamed reply into speakable chunks:
 * the first flushes early (first sentence end, else first clause,
 * else ~15 words) to minimize time-to-first-audio; later chunks
 * group up to ~3 sentences / ~40 words for prosody. Keep the rules
 * in sync with bluedirector/voice/agent.py. Web-only addition: never cut
 * inside an open ``` fence, so a code block reaches cleanForSpeech
 * whole (spoken as "code omitted.") instead of line by line. */

const SENTENCE_END = /[.!?…]+["'”’)\]]*\s+|\n+/g
const CLAUSE_END = /[,;:]\s+/
const TAIL_TOKEN = /[\w.]+$/
const DOTTED = /^[A-Za-z](?:\.[A-Za-z])+$/
const WORD = /\S+/g
const FENCE = /```/g

/** True when `s` ends inside an unclosed ``` code fence. */
function inFence(s: string): boolean {
  return (s.match(FENCE)?.length ?? 0) % 2 === 1
}
const ABBREVS = new Set([
  'mr', 'mrs', 'ms', 'dr', 'st', 'jr', 'sr', 'prof', 'rev',
  'hon', 'pres', 'gen', 'sgt', 'lt', 'col', 'capt', 'sen', 'rep',
  'vs', 'etc', 'no', 'fig', 'cf', 'ca', 'approx', 'est', 'misc',
  'inc', 'ltd', 'co', 'corp', 'dept', 'univ', 'assn', 'bros',
  'jan', 'feb', 'mar', 'apr', 'jun', 'jul', 'aug', 'sep', 'sept',
  'oct', 'nov', 'dec',
  'mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun',
  'sra', 'srta', 'dra', 'lic', 'ing', 'mtro', 'mtra', 'ud', 'uds',
  'ej', 'núm', 'pág', 'cap', 'sec', 'art', 'tel', 'av', 'ed', 'gob',
])

export class SpeechChunker {
  static FIRST_MAX_WORDS = 15
  static GROUP_MAX_SENTENCES = 3
  static GROUP_MAX_WORDS = 40

  private buf = ''
  private first = true

  feed(delta: string): string[] {
    this.buf += delta
    const out: string[] = []
    for (;;) {
      const cut = this.cutPoint()
      if (cut == null) return out
      const chunk = this.buf.slice(0, cut).trim()
      this.buf = this.buf.slice(cut)
      if (chunk) {
        this.first = false
        out.push(chunk)
      }
    }
  }

  flush(): string[] {
    const chunk = this.buf.trim()
    this.buf = ''
    return chunk ? [chunk] : []
  }

  private cutPoint(): number | null {
    const cut = this.rawCutPoint()
    if (cut == null || !inFence(this.buf.slice(0, cut))) return cut
    // The cut lands inside a code fence — move it to the first
    // sentence end after the fence closes (or wait for more text).
    const close = this.buf.indexOf('```', this.buf.lastIndexOf('```', cut - 1) + 3)
    if (close < 0) return null
    SENTENCE_END.lastIndex = close + 3
    const m = SENTENCE_END.exec(this.buf)
    return m ? m.index + m[0].length : null
  }

  private rawCutPoint(): number | null {
    const ends: number[] = []
    SENTENCE_END.lastIndex = 0
    let m: RegExpExecArray | null
    while ((m = SENTENCE_END.exec(this.buf)) !== null) {
      if (!this.isAbbrev(m)) ends.push(m.index + m[0].length)
      if (m.index === SENTENCE_END.lastIndex) SENTENCE_END.lastIndex++
    }
    if (this.first) {
      if (ends.length) return ends[0]
      const clause = CLAUSE_END.exec(this.buf)
      if (clause) return clause.index + clause[0].length
      return this.wordCut(SpeechChunker.FIRST_MAX_WORDS)
    }
    if (!ends.length) {
      return this.wordCut(SpeechChunker.GROUP_MAX_WORDS)
    }
    for (let i = 0; i < ends.length; i++) {
      if (
        i + 1 >= SpeechChunker.GROUP_MAX_SENTENCES ||
        this.wordCount(this.buf.slice(0, ends[i])) >=
          SpeechChunker.GROUP_MAX_WORDS
      ) {
        return ends[i]
      }
    }
    if (this.wordCount(this.buf) >= SpeechChunker.GROUP_MAX_WORDS) {
      return ends[ends.length - 1]
    }
    return null
  }

  private wordCount(s: string): number {
    return s.split(/\s+/).filter(Boolean).length
  }

  private wordCut(n: number): number | null {
    const words = [...this.buf.matchAll(WORD)]
    return words.length >= n
      ? words[n - 1].index + words[n - 1][0].length
      : null
  }

  /** A lone '.' after an abbreviation, initial or list marker is
   * not a sentence boundary. */
  private isAbbrev(m: RegExpExecArray): boolean {
    const punct = m[0]
    // '.!?…'.includes('') is true — matches Python's `in` on an
    // empty slice, so a single '.' is never an abbrev.
    if (punct[0] !== '.' || '.!?…'.includes(punct.slice(1, 2))) {
      return false
    }
    const tok = TAIL_TOKEN.exec(this.buf.slice(0, m.index))
    if (!tok) return false
    const word = tok[0]
    return (
      ABBREVS.has(word.toLowerCase()) ||
      (word.length === 1 && /^\p{L}$/u.test(word)) ||
      /^\d+$/.test(word) ||
      DOTTED.test(word)
    )
  }
}
