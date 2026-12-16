import { describe, expect, it } from 'vitest'
import { cleanForSpeech } from './speechText'

describe('cleanForSpeech', () => {
  it('replaces fenced code with "code omitted."', () => {
    expect(cleanForSpeech('Run this.\n```sh\nnpm test\n```\nDone.')).toBe(
      'Run this.\ncode omitted.\nDone.'
    )
  })

  it('swallows an unterminated fence', () => {
    expect(cleanForSpeech('Before.\n```\nconst x = 1')).toBe(
      'Before.\ncode omitted.'
    )
  })

  it('keeps inline code content, drops the backticks', () => {
    expect(cleanForSpeech('Run `npm test` now.')).toBe('Run npm test now.')
  })

  it('keeps link labels but maps bare URLs to "link"', () => {
    expect(cleanForSpeech('See [docs](https://example.com).')).toBe('See docs.')
    expect(cleanForSpeech('Visit https://example.com now.')).toBe(
      'Visit link now.'
    )
    expect(cleanForSpeech('Visit www.example.com now.')).toBe('Visit link now.')
  })

  it('keeps emails', () => {
    expect(cleanForSpeech('Mail me at dev@example.com.')).toBe(
      'Mail me at dev@example.com.'
    )
  })

  it('unwraps emphasis, including nested marks', () => {
    expect(cleanForSpeech('**bold** *it* ***both*** ~~gone~~')).toBe(
      'bold it both gone'
    )
  })

  it('strips headings, quotes and bullets', () => {
    expect(cleanForSpeech('## Title\n> note\n- item\n* other')).toBe(
      'Title\nnote\nitem\nother'
    )
  })

  it('drops horizontal rules', () => {
    expect(cleanForSpeech('Above.\n\n---\n\nBelow.')).toBe('Above.\nBelow.')
  })

  it('turns table rows into comma lines and drops separators', () => {
    const md = '| a | b |\n| --- | --- |\n| c | d |'
    expect(cleanForSpeech(md)).toBe('a, b\nc, d')
  })

  it('splits snake_case and path-ish word joiners', () => {
    expect(cleanForSpeech('call foo_bar\\baz next')).toBe(
      'call foo bar baz next'
    )
  })

  it('keeps # before a digit, drops it elsewhere', () => {
    expect(cleanForSpeech('issue #42 vs #topic')).toBe('issue #42 vs topic')
  })

  it('collapses blank lines, spaces and space before punctuation', () => {
    expect(cleanForSpeech('a  ,  b\n\n\n\nc')).toBe('a, b\nc')
  })

  it('returns an empty string for pure markup', () => {
    expect(cleanForSpeech('```\ncode only\n```')).toBe('code omitted.')
    expect(cleanForSpeech('---')).toBe('')
  })
})
