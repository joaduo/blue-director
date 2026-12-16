/** Page-facing helpers — selectors lean on the app's existing
 * title/placeholder hooks (the icon-first tooltip conventions). */
import { expect, type Page } from '@playwright/test'
import { agentBase } from './stack'

/** Thin REST wrapper over the test agent server. */
export const api = {
  async get<T = unknown>(path: string): Promise<T> {
    const res = await fetch(`${agentBase}${path}`)
    if (!res.ok) throw new Error(`${res.status}: ${await res.text()}`)
    return res.json() as Promise<T>
  },
  async post<T = unknown>(path: string, body?: unknown): Promise<T> {
    const res = await fetch(`${agentBase}${path}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body ?? {}),
    })
    if (!res.ok) throw new Error(`${res.status}: ${await res.text()}`)
    return res.json() as Promise<T>
  },
  newConversation(title?: string) {
    return api.post<{ ref: string; title: string }>(
      '/conversations/new',
      { title }
    )
  },
}

// -- selectors --------------------------------------------------------------

export const busDot = (page: Page) =>
  page.locator('span[title^="Event bus"]')
export const agentDot = (page: Page) =>
  page.locator('span[title^="Agent server"]')
export const voiceDot = (page: Page) =>
  page.locator('span[title^="Voice satellite"]')
export const composer = (page: Page) =>
  page.getByPlaceholder(/Message the secretary/)
export const sendButton = (page: Page) =>
  page.getByTitle(/^Send \(Enter\)/)
export const interruptButton = (page: Page) =>
  page.getByTitle(/^Interrupt turn/)
/** The highlighted (active) row in the conversations drawer, matched
 * by its ref — the drawer marks it with `aria-current`. */
export const activeConv = (page: Page, ref: string) =>
  page.locator('li[aria-current="true"]', { hasText: ref })
/** Chat bubble bodies (the whitespace-pre-wrap text divs). */
export const bubbles = (page: Page) =>
  page.locator('.whitespace-pre-wrap')

// -- flows ------------------------------------------------------------------

/** Open the app and wait for the WS handshake — the bus dot flips to
 * "connected" once hello_ack lands, and the header's focus toggle
 * appears a tick later once the snapshot sets `convs.current`
 * (sends into the composer before that draft-key flip can lose
 * their text). */
export async function openApp(page: Page) {
  await page.goto('/')
  await expect(busDot(page)).toHaveAttribute('title', /connected/, {
    timeout: 15_000,
  })
  await expect(page.getByTestId('focus-toggle')).toBeVisible()
}

/** Type into the composer and press Enter. */
export async function send(page: Page, text: string) {
  await composer(page).fill(text)
  await page.keyboard.press('Enter')
}
