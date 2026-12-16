import type { Page } from '@playwright/test'
import { test, expect } from '../fixtures'
import { api, busDot, openApp } from '../helpers'

/** Hands-free pause persistence: the brake is stored under
 * `localStorage['blueclient.handsfree.paused']` (value = cause) so a
 * page reload never silently reopens the mic; every resume path and
 * every hands-free disable clears it again. */

const stamp = () => `e2e-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`
const PAUSE_KEY = 'blueclient.handsfree.paused'

test.use({
  launchOptions: {
    args: [
      '--use-fake-device-for-media-stream',
      '--use-fake-ui-for-media-stream',
    ],
  },
  permissions: ['microphone'],
})

const primary = (page: Page) => page.getByTestId('voice-primary')
const pauseBar = (page: Page) =>
  page.getByRole('button', { name: /^(Pause|Resume) hands-free$/ })
const flag = (page: Page) =>
  page.evaluate((k) => localStorage.getItem(k), PAUSE_KEY)

test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => {
    localStorage.setItem(
      'blueclient.settings',
      JSON.stringify({
        voiceMode: true,
        handsFree: true,
        vad: true,
        autoSpeak: false,
        silenceThreshold: 1,
        trimSilences: false,
      })
    )
  })
})

test.describe('hands-free pause persistence @fast', () => {
  test('no flag: armed hands-free opens the mic on load', async ({
    page,
  }) => {
    await api.newConversation(`e2e hf fresh ${stamp()}`)
    await openApp(page)
    await expect(primary(page)).toHaveAttribute('title', /Listening/, {
      timeout: 10_000,
    })
    expect(await flag(page)).toBeNull()
  })

  test('manual pause writes the flag and survives a reload', async ({
    page,
  }) => {
    await api.newConversation(`e2e hf pause ${stamp()}`)
    await openApp(page)
    await expect(primary(page)).toHaveAttribute('title', /Listening/, {
      timeout: 10_000,
    })

    await pauseBar(page).click()
    await expect(primary(page)).toHaveAttribute(
      'title',
      /^Paused — tap to resume hands-free/
    )
    expect(await flag(page)).toBe('manual')

    await page.reload()
    await expect(busDot(page)).toHaveAttribute('title', /connected/, {
      timeout: 15_000,
    })
    await expect(primary(page)).toHaveAttribute('title', /^Paused/)
    await page.waitForTimeout(1200)
    await expect(primary(page)).toHaveAttribute('title', /^Paused/)
  })

  test('persisted pause keeps the mic closed; resume clears it', async ({
    page,
  }) => {
    await api.newConversation(`e2e hf resume ${stamp()}`)
    await page.addInitScript(
      (k) => localStorage.setItem(k, 'auto-silence'),
      PAUSE_KEY
    )
    await openApp(page)
    await expect(primary(page)).toHaveAttribute(
      'title',
      /Paused \(silent takes\) — tap to resume hands-free/
    )
    await page.waitForTimeout(1200)
    await expect(primary(page)).toHaveAttribute('title', /^Paused/)

    await primary(page).click()
    await expect(primary(page)).toHaveAttribute('title', /Listening/, {
      timeout: 10_000,
    })
    expect(await flag(page)).toBeNull()
  })

  test('switching hands-free off clears the flag', async ({ page }) => {
    await api.newConversation(`e2e hf off ${stamp()}`)
    await page.addInitScript(
      (k) => localStorage.setItem(k, 'manual'),
      PAUSE_KEY
    )
    await openApp(page)
    await expect(primary(page)).toHaveAttribute('title', /^Paused/)

    await page.getByTitle(/^Hands-free loop — on/).click()
    expect(await flag(page)).toBeNull()
    await expect(pauseBar(page)).toHaveCount(0)
  })
})
