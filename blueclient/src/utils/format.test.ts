import { describe, expect, it } from 'vitest'
import { formatDateTime, formatTime, formatTimeSeconds } from './format'

const d = new Date(2026, 11, 14, 13, 5, 9)

describe('formatTime', () => {
  it('renders hour and minute only', () => {
    const s = formatTime(d)
    expect(s).toMatch(/13|1/)
    expect(s).toMatch(/05/)
    expect(s).not.toMatch(/09/)
    expect(s).not.toMatch(/2026/)
  })

  it('accepts epoch ms and ISO strings', () => {
    expect(formatTime(d.getTime())).toBe(formatTime(d))
    expect(formatTime(d.toISOString())).toBe(formatTime(d))
  })
})

describe('formatTimeSeconds', () => {
  it('includes seconds', () => {
    expect(formatTimeSeconds(d)).toMatch(/09/)
  })
})

describe('formatDateTime', () => {
  it('renders date and time', () => {
    const s = formatDateTime(d)
    expect(s).toMatch(/2026/)
    expect(s).toMatch(/05/)
  })
})
