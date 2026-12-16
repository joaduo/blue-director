/** cleanForSpeech — turns a markdown reply into text that sounds
 * right through `speechSynthesis`. Chrome's voices read most markdown
 * symbols literally (the backtick comes out as "grave accent", `*` as
 * "asterisk", `_` as "underscore", `|` as "vertical bar"…), so every
 * utterance goes through here first (`useSpeech` is the single entry
 * point). Mirrors the Android client's `blue/SpeechText.kt` rules,
 * plus a final sweep of stray symbols.
 *
 * Decisions:
 * - Fenced code is replaced by "code omitted." — reading code aloud is
 *   noise; inline code keeps its content, only the backticks go.
 * - Links keep their label; bare URLs / `www.` hosts become "link"
 *   (Chrome spells URLs out character by character). Emails are kept:
 *   Chrome reads them as "name at host dot com", which is fine.
 * - `#` before a digit is kept (Chrome says "number 42"); any other
 *   `#` is dropped. `_` / `\` between word characters become a space
 *   (snake_case → "snake case"); `*` `~` `^` `<` `>` `[` `]` `{` `}`
 *   `|` and backticks are dropped wherever they survive.
 * - Sentence punctuation, quotes, parentheses, numbers, currency and
 *   percentages are left alone. */

const CODE_BLOCK = /```[\s\S]*?(?:```|$)/g
const INLINE_CODE = /`([^`]*)`/g
const IMAGE = /!\[([^\]]*)\]\([^)]*\)/g
const LINK = /\[([^\]]+)\]\([^)]*\)/g
const URL = /\b(?:https?:\/\/|www\.)\S+/gi
const HEADING = /^\s{0,3}#{1,6}\s+/gm
const QUOTE = /^\s{0,3}>\s?/gm
const BULLET = /^\s*[-*+]\s+/gm
const RULE = /^\s*([-*_=])(?:\s*\1){2,}\s*$/gm
// Not inside words, so snake_case and 2*3*4 survive this pass.
const EMPHASIS =
  /(?<![\w*_~])(\*\*|__|\*|_|~~)(\S(?:[\s\S]*?\S)?)\1(?![\w*_~])/g
const TABLE_SEPARATOR =
  /^\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?\s*$/gm
const PIPES = /\s*\|\s*/g
const WORD_JOINER = /(?<=[\p{L}\p{N}])[_\\]+(?=[\p{L}\p{N}])/gu
const HASH = /#(?!\d)/g
const STRAY = /[`*_~^<>[\]{}|\\]/g
const BLANK_LINES = /\n{2,}/g
const SPACES = /[ \t]{2,}/g
const SPACE_BEFORE_PUNCT = /[ \t]+([.,;:!?])/g

export function cleanForSpeech(text: string): string {
  let t = text
  t = t.replace(CODE_BLOCK, ' code omitted. ')
  t = t.replace(IMAGE, '$1')
  t = t.replace(LINK, '$1')
  t = t.replace(URL, 'link')
  t = t.replace(INLINE_CODE, '$1')
  t = t.replace(RULE, '')
  t = t.replace(TABLE_SEPARATOR, '')
  t = t.replace(HEADING, '')
  t = t.replace(QUOTE, '')
  t = t.replace(BULLET, '')
  // Twice, for nested marks like ***bold italic***.
  for (let i = 0; i < 2; i++) t = t.replace(EMPHASIS, '$2')
  t = t
    .split('\n')
    .map((line) =>
      (line.match(/\|/g)?.length ?? 0) >= 2
        ? line.trim().replace(/^\|+|\|+$/g, '').trim().replace(PIPES, ', ')
        : line
    )
    .join('\n')
  t = t.replace(WORD_JOINER, ' ')
  t = t.replace(HASH, ' ')
  t = t.replace(STRAY, ' ')
  t = t.replace(BLANK_LINES, '\n')
  t = t.replace(SPACES, ' ')
  t = t.replace(SPACE_BEFORE_PUNCT, '$1')
  t = t
    .split('\n')
    .map((line) => line.trim())
    .filter(Boolean)
    .join('\n')
  return t.trim()
}
