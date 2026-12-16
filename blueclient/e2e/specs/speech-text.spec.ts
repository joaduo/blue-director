/** cleanForSpeech + SpeechChunker fence handling — pure unit tests
 * (no page): the repo has no unit-test runner, so they ride the
 * Playwright harness, which transpiles the TS sources directly. */
import { test, expect } from '@playwright/test'
import { cleanForSpeech } from '../../src/services/speechText'
import { SpeechChunker } from '../../src/services/speechChunker'

const cases: [string, string, string][] = [
  ['inline code keeps its content', 'Run `npm install` now.', 'Run npm install now.'],
  ['code fence is omitted', 'Try this:\n```ts\nconst a = 1\n```\nDone.', 'Try this:\ncode omitted.\nDone.'],
  ['unclosed fence is omitted', 'Look:\n```py\nx = 1', 'Look:\ncode omitted.'],
  ['bold / italic / strike', 'This is **bold**, *it*, _also_ and ~~gone~~.', 'This is bold, it, also and gone.'],
  ['nested emphasis', '***very*** important', 'very important'],
  ['headings', '## Summary\nAll good.', 'Summary\nAll good.'],
  ['bullets', '- one\n* two\n+ three', 'one\ntwo\nthree'],
  ['blockquote', '> quoted text', 'quoted text'],
  ['rules', 'Above\n---\n***\n===\nBelow', 'Above\nBelow'],
  ['links keep their label', 'See [the docs](https://example.com/x) please.', 'See the docs please.'],
  ['images keep alt text', '![a cat](cat.png) here', 'a cat here'],
  ['bare URLs become "link"', 'Open https://example.com/a?b=1 now.', 'Open link now.'],
  ['www hosts become "link"', 'Visit www.example.com today', 'Visit link today'],
  ['emails are kept', 'Mail me at ana@example.com.', 'Mail me at ana@example.com.'],
  ['tables', '| a | b |\n|---|:-:|\n| 1 | 2 |', 'a, b\n1, 2'],
  ['snake_case and paths join with a space', 'Edit my_file in C:\\dir\\x', 'Edit my file in C: dir x'],
  ['stray symbols are dropped', 'a < b > c {d} [e] ^f ~g |h \\ * _', 'a b c d e f g h'],
  ['issue numbers keep #', 'Fixed #42 and #tag', 'Fixed #42 and tag'],
  ['backticks never survive', 'odd ` tick and ``` alone', 'odd tick and code omitted.'],
  ['multiplication keeps operands', '2*3*4', '2 3 4'],
  [
    'normal punctuation, numbers, currency, percent',
    'Costs $12.50 (about 15%)! Really? Yes: "ok"; it\'s fine, 3.14.',
    'Costs $12.50 (about 15%)! Really? Yes: "ok"; it\'s fine, 3.14.',
  ],
  ['accents and ñ untouched', '¿Qué tal, señora? ¡Muy bien!', '¿Qué tal, señora? ¡Muy bien!'],
  ['whitespace collapses', '  a   b \n\n\n  c  ', 'a b\nc'],
  ['pure markup speaks nothing', '---', ''],
]

test.describe('cleanForSpeech @fast', () => {
  for (const [name, input, expected] of cases) {
    test(name, () => {
      expect(cleanForSpeech(input)).toBe(expected)
    })
  }
})

test.describe('SpeechChunker fences @fast', () => {
  test('a streamed code block is one chunk, not line by line', () => {
    const c = new SpeechChunker()
    const text = 'Here it is.\n```python\ndef f():\n    return 1\n```\nThat is all. More text here.'
    const out: string[] = []
    for (const ch of text) out.push(...c.feed(ch))
    out.push(...c.flush())
    const fenced = out.filter((s) => s.includes('```'))
    expect(fenced).toHaveLength(1)
    expect(fenced[0]).toContain('def f():')
    expect(out.map(cleanForSpeech).join(' ')).not.toMatch(/def|return|`/)
  })

  test('chunking outside fences is unchanged', () => {
    const c = new SpeechChunker()
    expect(c.feed('First sentence. Second')).toEqual(['First sentence.'])
  })
})
