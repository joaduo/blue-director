/** Forwarded mic takes: send-path takes upload with
 * `POST /agent/transcribe?forward=1` — the server mints the turn and
 * pins the transcript to the conversation the take was dictated into,
 * so a switch while the upload is in flight can't reroute it. The
 * endpoint is faked per test (`page.route`); the turns it would have
 * dispatched are driven through the echo backend via the `bus`
 * fixture. Mic is Chromium's fake capture device; voice mode is open
 * so the big button drives `stopAndSend`. */
import type { Page, Request, Route } from '@playwright/test'
import { test, expect } from '../fixtures'
import { api, openApp } from '../helpers'
import { speechClientId } from '../speech'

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
        muted: true,
        autoSpeak: false,
        silenceThreshold: 1,
        trimSilences: false,
      })
    )
  })
})

/** Record a take on the big voice button and let it upload. */
async function record(page: Page) {
  await primary(page).click()
  await expect(primary(page)).toHaveAttribute('title', /Recording|Listening/)
  await page.waitForTimeout(700)
  await primary(page).click()
}

test.describe('forwarded takes', () => {
  test('uploads forward=1 pinned to the conversation on screen, then renders the turn', async ({
    page,
    bus,
    speech,
  }) => {
    const conv = await api.newConversation(`e2e forward ${stamp()}`)
    let upload: Request | null = null
    await page.route(/\/agent\/transcribe/, (route) => {
      upload = route.request()
      return route.fulfill({
        status: 202,
        json: { forwarded: true, turn_id: 'fw-e2e-1', ref: conv.ref },
      })
    })
    await openApp(page)
    await record(page)
    await expect.poll(() => upload).not.toBeNull()

    const url = new URL(upload!.url())
    expect(url.searchParams.get('forward')).toBe('1')
    expect(url.searchParams.get('origin')).toBe('web-mic')
    expect(url.searchParams.get('conversation')).toBe(conv.ref)
    const clientId = url.searchParams.get('client_id')
    expect(clientId).toBe(speechClientId(page))

    // The server-minted turn is tracked as ours: the button reports
    // a running answer until the turn's turn_end.
    await expect(primary(page)).toHaveAttribute(
      'title',
      /Agent responding/
    )

    // Drive the turn the voice server would have submitted — STT
    // done, the transcript sent on our behalf; the echo director
    // answers verbatim.
    const text = `forwarded ${stamp()}`
    bus.prompt(text, 'fw-e2e-1', clientId!)
    // Transcript renders as a user bubble + the echo reply — two
    // copies, like any own send.
    await expect(page.getByText(text, { exact: true })).toHaveCount(2)
    await expect(primary(page)).toHaveAttribute('title', /Tap to talk/)
  })

  test('a 200 fallback goes through the sync transcribe → send flow', async ({
    page,
  }) => {
    await api.newConversation(`e2e fwdfb ${stamp()}`)
    const text = `fallback take ${stamp()}`
    let upload: Request | null = null
    await page.route(/\/agent\/transcribe/, (route) => {
      upload = route.request()
      return route.fulfill({
        json: { forwarded: false, transcript: text, language: 'en' },
      })
    })
    await openApp(page)
    await record(page)
    await expect.poll(() => upload).not.toBeNull()
    expect(new URL(upload!.url()).searchParams.get('forward')).toBe('1')
    // Dispatch wasn't possible server-side: the client sent the
    // transcript itself — user bubble + echo reply.
    await expect(page.getByText(text, { exact: true })).toHaveCount(2)
  })

  test('a take ending in a background conversation clears its own-turn tracking', async ({
    page,
    bus,
  }) => {
    const a = await api.newConversation(`e2e fwda ${stamp()}`)
    let upload: Request | null = null
    let held: Route | null = null
    await page.route(/\/agent\/transcribe/, (route) => {
      upload = route.request()
      // Held — the 202 lands only once conversation B is on screen.
      held = route
    })
    await openApp(page)
    await record(page)
    await expect.poll(() => upload).not.toBeNull()
    const params = new URL(upload!.url()).searchParams
    expect(params.get('conversation')).toBe(a.ref)
    const clientId = params.get('client_id')!

    // Switch away before the take's turn exists anywhere.
    const b = await api.newConversation(`e2e fwdb ${stamp()}`)
    await expect(page.locator(`button[title*="(${b.ref})"]`)).toBeVisible()

    // The 202 lands with B on screen: the turn is tracked here even
    // though it will run in A.
    await held!.fulfill({
      status: 202,
      json: { forwarded: true, turn_id: 'fw-bg', ref: a.ref },
    })
    await expect(primary(page)).toHaveAttribute(
      'title',
      /Agent responding/
    )

    // The turn runs in A: every event is background here (its
    // speech_assign still names us — a user turn keeps its submitter —
    // but A isn't on screen, so nothing renders or speaks) — the finish
    // toasts and the bookkeeping clears (no `sending` leak).
    const text = `bg take ${stamp()}`
    bus.prompt(text, 'fw-bg', clientId, a.ref)
    await expect(page.getByText(/^Reply ready in/)).toBeVisible({
      timeout: 10_000,
    })
    await expect(page.getByText(text, { exact: true })).toHaveCount(0)
    await expect(primary(page)).toHaveAttribute('title', /Tap to talk/)
  })
})
