import { describe, expect, it } from 'vitest'
import { SpeechChunker } from './speechChunker'

const feedAll = (c: SpeechChunker, deltas: string[]) =>
  deltas.flatMap((d) => c.feed(d))

describe('SpeechChunker', () => {
  it('flushes the first sentence early', () => {
    const c = new SpeechChunker()
    expect(c.feed('Hello world. ')).toEqual(['Hello world.'])
  })

  it('cuts the first chunk at a clause when no sentence end exists', () => {
    const c = new SpeechChunker()
    expect(c.feed('a long clause without end, ')).toEqual([
      'a long clause without end,',
    ])
  })

  it('cuts the first chunk at ~15 words without punctuation', () => {
    const c = new SpeechChunker()
    const words = Array.from({ length: 20 }, (_, i) => `w${i}`).join(' ')
    const out = c.feed(words)
    expect(out).toHaveLength(1)
    expect(out[0]!.split(' ')).toHaveLength(15)
  })

  it('groups later chunks up to 3 sentences', () => {
    const c = new SpeechChunker()
    const out = feedAll(c, [
      'One. ',
      'Two. Three. Four. ',
      'Five.',
    ])
    // First chunk is the earliest cut; afterwards up to 3 sentences group.
    expect(out[0]).toBe('One.')
    expect(out[1]).toBe('Two. Three. Four.')
    expect(c.flush()).toEqual(['Five.'])
  })

  it('waits past sentence ends until a later group is full', () => {
    const c = new SpeechChunker()
    expect(c.feed('First. ')).toEqual(['First.'])
    // Only one end since the first cut — under the group threshold.
    expect(c.feed('Second. ')).toEqual([])
    expect(c.feed('Third. Fourth. ')).toEqual(['Second. Third. Fourth.'])
  })

  it('does not split on abbreviations or initials', () => {
    const c = new SpeechChunker()
    expect(c.feed('Mr. Smith went to Washington. ')).toEqual([
      'Mr. Smith went to Washington.',
    ])
  })

  it('does not split inside a number or a decimal tail', () => {
    const c = new SpeechChunker()
    expect(c.feed('Version 3. ships Monday. ')).toEqual([
      'Version 3. ships Monday.',
    ])
  })

  it('never cuts inside an open code fence', () => {
    const c = new SpeechChunker()
    expect(
      c.feed('Intro. ```\nconst x = 1.\nconst y = 2.\n')
    ).toEqual(['Intro.'])
    // Still inside the fence — nothing cut yet.
    expect(c.feed('const z = 3.\n')).toEqual([])
    const out = c.feed('```\nDone. ')
    expect(out).toEqual(['```\nconst x = 1.\nconst y = 2.\nconst z = 3.\n```\nDone.'])
  })

  it('holds a cut until the fence closes when no end follows', () => {
    const c = new SpeechChunker()
    expect(c.feed('Start. ```\ncode line. ')).toEqual(['Start.'])
    expect(c.flush()).toEqual(['```\ncode line.'])
  })

  it('flush returns the trimmed remainder', () => {
    const c = new SpeechChunker()
    c.feed('partial tail')
    expect(c.flush()).toEqual(['partial tail'])
    expect(c.flush()).toEqual([])
  })

  it('streams split deltas seamlessly', () => {
    const c = new SpeechChunker()
    expect(c.feed('Hello, wor')).toEqual(['Hello,'])
    // Past the first chunk sentences group — two ends stay buffered.
    expect(c.feed('ld! How are you? ')).toEqual([])
    expect(c.flush()).toEqual(['world! How are you?'])
  })
})
