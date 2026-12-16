/** Page-facing helpers — same convention as e2e/helpers.ts: selectors
 * lean on the app's title/placeholder hooks, no data-testid. Kept
 * standalone so this suite shares nothing with the owned-stack one. */
import { expect, type Page } from '@playwright/test'

// -- selectors --------------------------------------------------------------

export const busDot = (page: Page) =>
  page.locator('span[title^="Event bus"]')
export const agentDot = (page: Page) =>
  page.locator('span[title^="Agent server"]')
export const composer = (page: Page) =>
  page.getByPlaceholder(/Message the secretary/)
export const sendButton = (page: Page) =>
  page.getByTitle(/^Send \(Enter\)/)
/** The forced-login modal's heading — absence means the session
 * authenticated. */
export const authModal = (page: Page) =>
  page.getByRole('heading', { name: 'Server login', exact: true })
/** Chat bubble bodies (the whitespace-pre-wrap text divs). */
export const bubbles = (page: Page) => page.locator('.whitespace-pre-wrap')
/** The current conversation's ref chip in the stage header — renders
 * only once the hello_ack snapshot is applied (`convs.current` set),
 * which is also when the composer's draft key is the real `sec:<ref>`
 * instead of the orphan `sec:none`. */
const convRefChip = (page: Page) =>
  page.locator('button[title^="Conversation - "] span.font-mono')

// -- flows ------------------------------------------------------------------

/** Open the app and wait until it is interactive: bus connected AND
 * the snapshot applied (the ref chip in the header). The dot alone
 * flips at WS open — typing in that window strands text in the
 * `sec:none` draft and drops the send. */
export async function openApp(page: Page) {
  await page.goto('/')
  await expect(busDot(page)).toHaveAttribute('title', /connected/, {
    timeout: 15_000,
  })
  await expect(convRefChip(page)).toBeVisible({ timeout: 15_000 })
}

/** Type into the composer and press Enter. */
export async function send(page: Page, text: string) {
  await composer(page).fill(text)
  await page.keyboard.press('Enter')
}
