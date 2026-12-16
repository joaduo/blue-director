import type { Page } from '@playwright/test'
import { test, expect } from '../fixtures'
import { api, composer, interruptButton, openApp, send } from '../helpers'

/** Prompt queue visibility + editing: the chat's queue indicator and
 * viewer (drop a waiting prompt), and voice mode's two contextual
 * buttons — queue a take mid-turn, cancel a take. Long turns come
 * from the echo backend's `!sleep N` hook; the mic is Chromium's fake
 * capture device and /agent/transcribe is faked per test. */

const stamp = () => `e2e-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`

test.use({
  launchOptions: {
    args: [
      '--use-fake-device-for-media-stream',
      '--use-fake-ui-for-media-stream',
    ],
  },
  permissions: ['microphone'],
})

const indicator = (page: Page) => page.getByTestId('queue-indicator')
const viewer = (page: Page) => page.getByTestId('queue-viewer')
const secondary = (page: Page) => page.getByTestId('voice-secondary')
const primary = (page: Page) => page.getByTestId('voice-primary')
const queuedBadge = (page: Page) =>
  page.getByTitle(/^Queued — sent when the running turn/)

async function storedOrder(needles: string[]) {
  const session = await api.get<{ ref: string }>('/session')
  const res = await api.get<{ events: { type: string; text?: string }[] }>(
    `/conversations/${encodeURIComponent(session.ref)}/events?kinds=user_message,agent_message`
  )
  return res.events
    .map((e) => `${e.type}:${e.text}`)
    .filter((t) => needles.some((n) => t.includes(n)))
}

/** Count /agent/transcribe uploads, answering with `transcript`. */
async function fakeTranscribe(page: Page, transcript: string) {
  const calls = { n: 0 }
  await page.route(/\/agent\/transcribe/, (route) => {
    calls.n++
    return route.fulfill({
      json: { transcript, language: 'en', forwarded: false },
    })
  })
  return calls
}

test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => {
    localStorage.setItem(
      'blueclient.settings',
      JSON.stringify({
        voiceMode: false,
        handsFree: false,
        autoSpeak: false,
        silenceThreshold: 1,
        trimSilences: false,
      })
    )
  })
})

test.describe('queue viewer', () => {
  test('dots per queued prompt; dropping one keeps it from running', async ({
    page,
  }) => {
    await api.newConversation(`e2e queue viewer ${stamp()}`)
    await openApp(page)
    const one = `uno ${stamp()}`
    const two = `dos ${stamp()}`
    const three = `tres ${stamp()}`
    await expect(indicator(page)).toHaveCount(0)
    await send(page, `!sleep 4 ${one}`)
    await expect(interruptButton(page)).toBeVisible()

    await send(page, two)
    await expect(queuedBadge(page)).toHaveCount(1)
    await send(page, three)
    await expect(queuedBadge(page)).toHaveCount(2)

    // One dot per waiting prompt; the viewer lists them in order.
    await expect(indicator(page).locator('span')).toHaveCount(2)
    await indicator(page).click()
    await expect(viewer(page).locator('li')).toHaveCount(2)
    await expect(viewer(page).locator('li').nth(0)).toContainText(two)
    await expect(viewer(page).locator('li').nth(1)).toContainText(three)

    // Drop the first: gone from the viewer and the chat.
    await viewer(page).getByTitle(/^Drop queued prompt 1/).click()
    await expect(viewer(page).locator('li')).toHaveCount(1)
    await expect(viewer(page).locator('li').nth(0)).toContainText(three)
    await expect(page.getByText(two, { exact: true })).toHaveCount(0)
    await expect(indicator(page).locator('span')).toHaveCount(1)

    // The running turn is untouched; only the survivor runs after it.
    await expect(page.getByText(one, { exact: true })).toHaveCount(1, {
      timeout: 10_000,
    })
    await expect(page.getByText(three, { exact: true })).toHaveCount(2)
    await expect(indicator(page)).toHaveCount(0)
    await expect(interruptButton(page)).toHaveCount(0)
    expect(await storedOrder([one, two, three])).toEqual([
      `user_message:!sleep 4 ${one}`,
      `agent_message:${one}`,
      `user_message:${three}`,
      `agent_message:${three}`,
    ])
  })

  test('menu stays inside a narrow viewport; snippet truncates; pencil edits', async ({
    page,
  }) => {
    await page.setViewportSize({ width: 320, height: 720 })
    await api.newConversation(`e2e queue menu ${stamp()}`)
    await openApp(page)
    const one = `uno ${stamp()}`
    const long = `long ${stamp()} ${'x'.repeat(200)}`
    await send(page, `!sleep 5 ${one}`)
    await expect(interruptButton(page)).toBeVisible()
    await send(page, long)
    await expect(queuedBadge(page)).toHaveCount(1)

    await indicator(page).click()
    const menu = viewer(page)
    await expect(menu).toBeVisible()
    // Right-aligned to the dot but clamped: nothing clipped on either
    // side of a 320px viewport.
    const box = await menu.boundingBox()
    expect(box).not.toBeNull()
    expect(box!.x).toBeGreaterThanOrEqual(0)
    expect(box!.x + box!.width).toBeLessThanOrEqual(320)
    // Truncated snippet with an ellipsis — the tail is not rendered.
    const row = menu.locator('li').nth(0)
    await expect(row).toContainText('…')
    await expect(row).not.toContainText('x'.repeat(160))
    // Pencil: unqueues the prompt and loads its text into the composer.
    await row.getByTitle(/load the text into the composer/).click()
    await expect(queuedBadge(page)).toHaveCount(0)
    await expect(indicator(page)).toHaveCount(0)
    await expect(
      page.getByPlaceholder(/Message the secretary/)
    ).toHaveValue(long)
  })

  test('editing a queued prompt in voice mode drops to the text composer', async ({
    page,
  }) => {
    await api.newConversation(`e2e queue edit voice ${stamp()}`)
    await openApp(page)
    const one = `uno ${stamp()}`
    const two = `dos ${stamp()}`
    await send(page, `!sleep 5 ${one}`)
    await expect(interruptButton(page)).toBeVisible()
    await send(page, two)
    await expect(queuedBadge(page)).toHaveCount(1)

    // Switch to voice mode — the queue indicator lives in its bar too.
    await page.getByTitle(/^Voice mode/).click()
    await expect(primary(page)).toBeVisible()

    // Pencil: unqueues the prompt, drops to text mode with the text
    // loaded into the composer.
    await indicator(page).click()
    await viewer(page)
      .getByTitle(/load the text into the composer/)
      .click()
    await expect(primary(page)).toHaveCount(0)
    await expect(queuedBadge(page)).toHaveCount(0)
    await expect(composer(page)).toHaveValue(two)
  })

  test('waiting prompts fold into one merged turn', async ({ page }) => {
    await api.newConversation(`e2e queue merge ${stamp()}`)
    await openApp(page)
    const one = `uno ${stamp()}`
    const two = `dos ${stamp()}`
    const three = `tres ${stamp()}`
    await send(page, `!sleep 4 ${one}`)
    await expect(interruptButton(page)).toBeVisible()
    await send(page, two)
    await send(page, three)
    await expect(queuedBadge(page)).toHaveCount(2)

    // The running turn ends: both queued prompts fold into ONE turn —
    // the queue clears and the joined text renders once per side.
    await expect(page.getByText(one, { exact: true })).toHaveCount(1, {
      timeout: 10_000,
    })
    await expect(queuedBadge(page)).toHaveCount(0)
    await expect(indicator(page)).toHaveCount(0)
    await expect(interruptButton(page)).toHaveCount(0, { timeout: 10_000 })
    const joined = `${two}\n\n----------\n\n${three}`
    // One user bubble holds the whole batch (the winner's optimistic
    // bubble took the joined text); the folded bubble is gone.
    await expect(
      page.locator('.whitespace-pre-wrap', { hasText: '----------' })
    ).toHaveCount(2)
    await expect(page.getByText(two, { exact: true })).toHaveCount(0)
    await expect(page.getByText(three, { exact: true })).toHaveCount(0)
    expect(await storedOrder([one, two, three])).toEqual([
      `user_message:!sleep 4 ${one}`,
      `agent_message:${one}`,
      `user_message:${joined}`,
      `agent_message:${joined}`,
    ])
  })
})

test.describe('voice mode queue / cancel', () => {
  test('mid-turn: the small button records a take that gets queued', async ({
    page,
  }) => {
    await api.newConversation(`e2e voice queue ${stamp()}`)
    const take = `tomado ${stamp()}`
    const calls = await fakeTranscribe(page, take)
    await openApp(page)
    const one = `uno ${stamp()}`
    await send(page, `!sleep 5 ${one}`)
    await expect(interruptButton(page)).toBeVisible()
    await page.getByTitle(/^Voice mode/).click()

    // Agent responding: big = interrupt, small = queue.
    await expect(primary(page)).toHaveAttribute('title', /tap to interrupt/)
    await expect(secondary(page)).toHaveAttribute('title', /^Queue voice message/)
    await secondary(page).click()

    // Recording mid-turn: big = send (queues), small = cancel.
    await expect(primary(page)).toHaveAttribute('title', /^Recording — tap to queue/)
    await expect(secondary(page)).toHaveAttribute('title', /^Cancel take/)
    await page.waitForTimeout(700)
    await primary(page).click()

    await expect(queuedBadge(page)).toHaveCount(1)
    await expect(page.getByText(take, { exact: true })).toHaveCount(1)
    expect(calls.n).toBe(1)
    await expect(indicator(page).locator('span')).toHaveCount(1)

    // The original turn finishes intact, then the take runs.
    await expect(page.getByText(one, { exact: true })).toHaveCount(1, {
      timeout: 10_000,
    })
    await expect(page.getByText(take, { exact: true })).toHaveCount(2, {
      timeout: 10_000,
    })
    expect(await storedOrder([one, take])).toEqual([
      `user_message:!sleep 5 ${one}`,
      `agent_message:${one}`,
      `user_message:${take}`,
      `agent_message:${take}`,
    ])
  })

  test('the small button cancels a take: nothing transcribed or sent', async ({
    page,
  }) => {
    await api.newConversation(`e2e voice cancel ${stamp()}`)
    const take = `nunca ${stamp()}`
    const calls = await fakeTranscribe(page, take)
    await page.addInitScript(() => {
      const s = JSON.parse(localStorage.getItem('blueclient.settings') || '{}')
      localStorage.setItem(
        'blueclient.settings',
        JSON.stringify({ ...s, voiceMode: true })
      )
    })
    await openApp(page)

    // Idle: the small button has no role.
    await expect(secondary(page)).toBeDisabled()
    await primary(page).click()
    await expect(secondary(page)).toHaveAttribute('title', /^Cancel take/)
    await page.waitForTimeout(500)
    await secondary(page).click()

    await expect(primary(page)).toHaveAttribute('title', /^Tap to talk/)
    await expect(secondary(page)).toBeDisabled()
    await page.waitForTimeout(500)
    expect(calls.n).toBe(0)
    await expect(page.getByText(take, { exact: true })).toHaveCount(0)
  })
})
