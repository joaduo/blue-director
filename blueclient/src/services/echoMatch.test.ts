import { describe, expect, it } from 'vitest'
import {
  EchoLedger,
  MAX_ECHO_TURNS,
  echoMatches,
  normText,
  trimEchoes,
} from './echoMatch'

describe('normText', () => {
  it('trims and collapses whitespace', () => {
    expect(normText('  hello   world \n')).toBe('hello world')
    expect(normText('a\n\nb\tc')).toBe('a b c')
    expect(normText('')).toBe('')
  })

  it('makes chunk/stream text equal to its stored echo', () => {
    expect(normText('First line.\nSecond line.')).toBe(
      normText('First line.  Second line.')
    )
  })
})

describe('echoMatches', () => {
  it('compares by n when both sides carry one', () => {
    const e = { n: 2, norm: 'stale text' }
    expect(echoMatches(e, 2, 'different text')).toBe(true)
    expect(echoMatches(e, 3, 'stale text')).toBe(false)
  })

  it('falls back to normalized text when either side lacks n', () => {
    const e = { n: -1, norm: 'reply text' }
    expect(echoMatches(e, 0, 'reply text')).toBe(true)
    expect(echoMatches(e, -1, 'reply text')).toBe(true)
    expect(echoMatches(e, -1, 'other text')).toBe(false)
  })

  it('does not let a matching text beat a mismatched n pair', () => {
    const e = { n: 0, norm: 'same' }
    expect(echoMatches(e, 1, 'same')).toBe(false)
  })
})

describe('trimEchoes', () => {
  it('bounds the map at MAX_ECHO_TURNS, oldest first', () => {
    const map = new Map<string, number[]>()
    for (let i = 0; i < MAX_ECHO_TURNS + 5; i++) map.set(`t${i}`, [i])
    trimEchoes(map)
    expect(map.size).toBe(MAX_ECHO_TURNS)
    expect(map.has('t0')).toBe(false)
    expect(map.has('t4')).toBe(false)
    expect(map.has(`t${MAX_ECHO_TURNS + 4}`)).toBe(true)
  })

  it('leaves a map under the bound untouched', () => {
    const map = new Map([['a', [1]]])
    trimEchoes(map)
    expect(map.get('a')).toEqual([1])
  })
})

describe('EchoLedger', () => {
  it('a boundary after its stored echo renders nothing (boundarySeen)', () => {
    const l = new EchoLedger()
    l.noteEcho('t1', 3, 'reply text')
    expect(l.boundarySeen('t1', 3, 'anything')).toBe(true)
    // consumed — a second boundary for the same message matches nothing
    expect(l.boundarySeen('t1', 3, 'anything')).toBe(false)
  })

  it('a stored echo after its boundary returns the closed bubble id', () => {
    const l = new EchoLedger()
    l.noteBoundary('t1', 42, 1, 'reply text')
    expect(l.takeEcho('t1', 1, 'other')).toBe(42)
    expect(l.takeEcho('t1', 1, 'other')).toBeUndefined()
  })

  it('matches by norm when n is absent on either side', () => {
    const l = new EchoLedger()
    l.noteBoundary('t1', 7, -1, 'same text')
    expect(l.takeEcho('t1', 0, 'same text')).toBe(7)
    expect(l.boundarySeen('t2', -1, 'x')).toBe(false)
  })

  it('a mismatched n never falls back to equal text', () => {
    const l = new EchoLedger()
    l.noteBoundary('t1', 9, 0, 'same')
    expect(l.takeEcho('t1', 1, 'same')).toBeUndefined()
  })

  it('forgetTurn drops both ledgers for the turn only', () => {
    const l = new EchoLedger()
    l.noteBoundary('t1', 1, 0, 'a')
    l.noteEcho('t1', 0, 'b')
    l.noteBoundary('t2', 2, 0, 'c')
    l.forgetTurn('t1')
    expect(l.takeEcho('t1', 0, 'a')).toBeUndefined()
    expect(l.boundarySeen('t1', 0, 'b')).toBe(false)
    expect(l.takeEcho('t2', 0, 'c')).toBe(2)
  })

  it('clear resets everything (conversation switch)', () => {
    const l = new EchoLedger()
    l.noteBoundary('t1', 1, 0, 'a')
    l.noteEcho('t2', 0, 'b')
    l.clear()
    expect(l.takeEcho('t1', 0, 'a')).toBeUndefined()
    expect(l.boundarySeen('t2', 0, 'b')).toBe(false)
  })

  it('bounds each ledger at MAX_ECHO_TURNS', () => {
    const l = new EchoLedger()
    for (let i = 0; i < MAX_ECHO_TURNS + 3; i++) {
      l.noteBoundary(`t${i}`, i, 0, 'x')
      l.noteEcho(`t${i}`, 0, 'x')
    }
    expect(l.takeEcho('t0', 0, 'x')).toBeUndefined()
    expect(l.boundarySeen('t0', 0, 'x')).toBe(false)
    expect(l.takeEcho(`t${MAX_ECHO_TURNS + 2}`, 0, 'x')).toBe(MAX_ECHO_TURNS + 2)
    expect(l.boundarySeen(`t${MAX_ECHO_TURNS + 2}`, 0, 'x')).toBe(true)
  })
})
