import { expect, type Page } from '@playwright/test'
import { openApp } from './helpers'
import type { Bus } from './bus'

/** The stored journal `message` frame alone — for emit sequences
 * where the `agent_message` record arrives separately (a reconciling
 * stored echo or a boundary-driven partial). The journal stage renders
 * frames, not records, so a bubble-asserting spec needs one. */
export function journalMessage(bus: Bus, turnId: string, text: string) {
  bus.journal(turnId, 'message', { text }, 'e2e-speech')
}

/** `agent_message` record + stored journal `message` frame together.
 * `quiet` marks the frame text with the `__QUIET__` token the client
 * strips; `n`/`lang`/`source` ride the record. */
export function agentMessage(
  bus: Bus,
  ev: { turn_id: string; text: string; quiet?: boolean; n?: number; lang?: string; source?: string }
) {
  const { quiet, ...record } = { source: 'e2e-speech', ...ev }
  bus.emit('agent_message', quiet ? { ...record, quiet: true } : record)
  bus.journal(
    ev.turn_id,
    'message',
    { text: quiet ? `__QUIET__ ${ev.text}` : ev.text },
    record.source as string
  )
}

export interface SpeechRecord {
  event: string
  text?: string
  /** Utterance language/voice at the moment the event was recorded —
   * restamped chunks differ between their enqueue and start rows. */
  lang?: string
  voice?: string | null
}

interface SpeechControl {
  records: SpeechRecord[]
  historyRequests: number
  historyPending: number
  start(): void
  finish(error?: boolean): void
}

declare global {
  interface Window {
    __speech: SpeechControl
  }
}

const clientIds = new WeakMap<Page, string>()

export function speechClientId(page: Page) {
  const id = clientIds.get(page)
  if (!id) throw new Error('Browser WS hello has not been observed')
  return id
}

export async function installSpeech(page: Page) {
  page.on('websocket', (ws) => {
    ws.on('framesent', (frame) => {
      const event = JSON.parse(String(frame.payload))
      if (event.type === 'hello' && event.client === 'web') clientIds.set(page, event.client_id)
    })
  })
  await page.addInitScript(() => {
    class Utterance extends EventTarget {
      text: string
      rate = 1
      lang = ''
      voice: { voiceURI?: string } | null = null
      onstart: ((e: Event) => void) | null = null
      onend: ((e: Event) => void) | null = null
      onerror: ((e: Event) => void) | null = null
      constructor(text = '') {
        super()
        this.text = text
      }
    }
    const records: SpeechRecord[] = []
    let queue: Utterance[] = []
    let active: Utterance | null = null
    const fire = (u: Utterance, type: 'start' | 'end' | 'error') => {
      records.push({ event: type, text: u.text, lang: u.lang, voice: u.voice?.voiceURI ?? null })
      const event = new Event(type)
      u[`on${type}`]?.(event)
      u.dispatchEvent(event)
    }
    window.__speech = {
      records,
      historyRequests: 0,
      historyPending: 0,
      start() {
        if (active) throw new Error('An utterance is already active')
        active = queue.shift() ?? null
        if (!active) throw new Error('No queued utterance')
        const u = active
        setTimeout(() => { if (active === u) fire(u, 'start') }, 0)
      },
      finish(error = false) {
        if (!active) throw new Error('No active utterance')
        const u = active
        active = null
        setTimeout(() => fire(u, error ? 'error' : 'end'), 0)
      },
    }
    const fetch = window.fetch.bind(window)
    window.fetch = async (...args) => {
      const input = args[0]
      const url = input instanceof Request ? input.url : String(input)
      // History requests: the REST range endpoint of the bus contract.
      if (!/\/agent\/conversations\/[^?]*\/events/.test(url)) return fetch(...args)
      window.__speech.historyRequests++
      window.__speech.historyPending++
      const settled = () => requestAnimationFrame(() => { window.__speech.historyPending-- })
      try {
        const response = await fetch(...args)
        const json = response.json.bind(response)
        response.json = async () => {
          try {
            return await json()
          } finally {
            settled()
          }
        }
        if (!response.ok) settled()
        return response
      } catch (error) {
        settled()
        throw error
      }
    }
    const synth = Object.assign(new EventTarget(), {
      onvoiceschanged: null,
      getVoices: () => [],
      speak(u: Utterance) {
        queue.push(u)
        records.push({ event: 'enqueue', text: u.text, lang: u.lang, voice: u.voice?.voiceURI ?? null })
      },
      cancel() {
        records.push({ event: 'cancel' })
        const canceled = [...(active ? [active] : []), ...queue]
        active = null
        queue = []
        for (const u of canceled) setTimeout(() => fire(u, 'error'), 0)
      },
      pause() {},
      resume() {
        records.push({ event: 'resume' })
      },
    })
    Object.defineProperties(synth, {
      speaking: { get: () => active !== null },
      pending: { get: () => queue.length > 0 },
      paused: { get: () => false },
    })
    Object.defineProperty(window, 'speechSynthesis', { configurable: true, value: synth })
    Object.defineProperty(window, 'SpeechSynthesisUtterance', { configurable: true, value: Utterance })
  })
}

export const speechRecords = (page: Page) =>
  page.evaluate(() => window.__speech.records)

export async function queuedText(page: Page) {
  const records = await speechRecords(page)
  return records.filter((r) => r.event === 'enqueue').map((r) => r.text).join(' ').replace(/\s+/g, ' ').trim()
}

// -- shared spec flows -------------------------------------------------------

/** The agent-side bubble wrapping an exact reply text. */
export const agentBubble = (page: Page, text: string) =>
  page.locator('div.group.justify-start').filter({ has: page.getByText(text, { exact: true }) })

/** Open (or reload) the app, then wait out the snapshot-driven
 * history fetch so later assertions aren't racing it. */
export async function navigateReady(page: Page, reload = false) {
  if (reload) await page.reload()
  else await openApp(page)
  await expect.poll(() => page.evaluate(() => window.__speech.historyRequests), {
    message: 'Wait for the snapshot-driven history request',
  }).toBeGreaterThanOrEqual(1)
  await expect.poll(() => page.evaluate(() => window.__speech.historyPending), {
    message: 'Wait for history JSON consumption and rendering',
  }).toBe(0)
  await expect.poll(() => speechClientId(page)).toBeTruthy()
}

/** Play back every queued utterance, asserting the speaking
 * indicator rides each one (pass `indicators=false` to skip). */
export async function drain(page: Page, text: string | string[], indicators = true) {
  const count = (await speechRecords(page)).filter((r) => r.event === 'enqueue').length
  const ended = (await speechRecords(page)).filter((r) => r.event === 'end').length
  for (let i = ended; i < count; i++) {
    await page.evaluate(() => window.__speech.start())
    await expect.poll(async () => (await speechRecords(page)).filter((r) => r.event === 'start').length).toBe(i + 1)
    if (indicators) {
      await expect(agentBubble(page, Array.isArray(text) ? text[i - ended]! : text).getByTitle('Stop speaking', { exact: true })).toHaveCount(1)
      await expect(page.getByTitle('Stop speaking', { exact: true })).toHaveCount(1)
    }
    await page.evaluate(() => window.__speech.finish())
    await expect.poll(async () => (await speechRecords(page)).filter((r) => r.event === 'end').length).toBe(i + 1)
  }
  await expect(page.getByTitle('Stop speaking', { exact: true })).toHaveCount(0)
}

/** A stored notice rendered after everything emitted before it. */
export async function barrier(page: Page, bus: Bus) {
  const text = `barrier-${crypto.randomUUID()}`
  bus.emit('notice', { text })
  await expect(page.getByText(text, { exact: true })).toBeVisible()
}
