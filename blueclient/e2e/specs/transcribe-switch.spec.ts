/** Conversation switch mid-transcribe: a take's upload is pinned to
 * the conversation it was dictated into and its "transcribing" busy
 * state is scoped the same way — a long transcription still in flight
 * from conversation A must not block recording/sending a take in
 * conversation B. /agent/transcribe is faked; the first upload is
 * held until released. Mic is Chromium's fake capture device. */
import type { Page, Route } from '@playwright/test'
import { test, expect } from '../fixtures'
import { api, openApp } from '../helpers'

const stamp = () => `e2e-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`
const primary = (page: Page) => page.getByTestId('voice-primary')

test.use({
  launchOptions: {
    args: [
      '--use-fake-device-for-media-stream',
      '--use-fake-ui-for-media-stream',
    ],
  },
  permissions: ['microphone'],
})

test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => {
    localStorage.setItem(
      'blueclient.settings',
      JSON.stringify({
        voiceMode: true,
        handsFree: false,
        autoSpeak: false,
        silenceThreshold: 1,
        trimSilences: false,
      })
    )
  })
})

test('a transcribe in flight in A does not block a take in B @fast', async ({
  page,
}) => {
  const a = await api.newConversation(`e2e transA ${stamp()}`)
  const textA = `first ${stamp()}`
  const textB = `second ${stamp()}`
  // First upload hangs until released; later uploads answer at once.
  let held: Route | null = null
  await page.route(/\/agent\/transcribe/, (route) => {
    if (!held) {
      held = route
      return
    }
    return route.fulfill({
      json: { forwarded: false, transcript: textB, language: 'en' },
    })
  })
  await openApp(page)

  // Take in A: record, stop — its upload is now held mid-transcribe.
  await primary(page).click()
  await expect(primary(page)).toHaveAttribute('title', /Recording|Listening/)
  await page.waitForTimeout(700)
  await primary(page).click()
  await expect.poll(() => held).not.toBeNull()

  // Switch to B while A's transcribe is still uploading: the talk
  // button must not be stuck in "Transcribing…" — it records.
  const b = await api.newConversation(`e2e transB ${stamp()}`)
  await expect(page.locator(`button[title*="(${b.ref})"]`)).toBeVisible()
  await expect(primary(page)).toHaveAttribute('title', /Tap to talk/)
  await primary(page).click()
  await expect(primary(page)).toHaveAttribute('title', /Recording/)
  await page.waitForTimeout(700)
  await primary(page).click()

  // B's take transcribes and runs — user bubble + echo reply.
  await expect(page.getByText(textB, { exact: true })).toHaveCount(2, {
    timeout: 10_000,
  })

  // A's upload lands after the fact: its turn is pinned to A and
  // runs in the background — a "reply ready" toast, no leak into B.
  await held!.fulfill({
    json: { forwarded: false, transcript: textA, language: 'en' },
  })
  await expect(page.getByText(/^Reply ready in/)).toBeVisible({
    timeout: 10_000,
  })
  await expect(page.getByText(textA, { exact: true })).toHaveCount(0)
  await expect(primary(page)).toHaveAttribute('title', /Tap to talk/)
})
