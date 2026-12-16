/** Composer dictation inserts the transcript at the caret instead of
 * replacing the draft. Drives the real mic button on Chromium's fake
 * capture device; /agent/transcribe is faked per test. */
import type { Page } from '@playwright/test'
import { test, expect } from '../fixtures'
import { composer, openApp } from '../helpers'

const micButton = (page: Page) => page.getByTitle(/^Record voice message/)
const stopButton = (page: Page) => page.getByTitle(/^Stop recording/)

// Chromium's fake capture device: a steady tone, enough to pass the
// voiced threshold so the take is uploaded. File-level: launchOptions
// force a fresh worker.
test.use({
  launchOptions: {
    args: [
      '--use-fake-device-for-media-stream',
      '--use-fake-ui-for-media-stream',
    ],
  },
  permissions: ['microphone'],
})

test.describe('composer dictation', () => {
  async function dictate(page: Page, transcript: string) {
    await page.route(/\/agent\/transcribe/, (route) =>
      route.fulfill({ json: { transcript, language: 'en', forwarded: false } })
    )
    await micButton(page).click()
    await expect(stopButton(page)).toBeVisible()
    await page.waitForTimeout(700)
    await stopButton(page).click()
    await expect(micButton(page)).toBeEnabled()
  }

  test.beforeEach(async ({ page }) => {
    await page.addInitScript(() => {
      localStorage.setItem(
        'blueclient.settings',
        JSON.stringify({
          autoSendMic: false,
          voiceMode: false,
          silenceThreshold: 1,
          trimSilences: false,
        })
      )
    })
    await openApp(page)
  })

  test('transcript is inserted at the caret, not replacing the draft @fast', async ({ page }) => {
    const box = composer(page)
    await box.fill('hello world')
    // Caret between "hello" and " world".
    await box.evaluate((el: HTMLTextAreaElement) => el.setSelectionRange(5, 5))
    await dictate(page, 'brave new')
    await expect(box).toHaveValue('hello brave new world')
    const caret = await box.evaluate((el: HTMLTextAreaElement) => [
      el.selectionStart,
      el.selectionEnd,
    ])
    expect(caret).toEqual([15, 15])
    await expect(box).toBeFocused()
  })

  test('transcript replaces the selection', async ({ page }) => {
    const box = composer(page)
    await box.fill('say WRONG please')
    await box.evaluate((el: HTMLTextAreaElement) => el.setSelectionRange(4, 9))
    await dictate(page, 'right')
    await expect(box).toHaveValue('say right please')
  })

  test('transcript appends with a separating space', async ({ page }) => {
    const box = composer(page)
    await box.fill('first')
    await box.evaluate((el: HTMLTextAreaElement) => el.setSelectionRange(5, 5))
    await dictate(page, 'second')
    await expect(box).toHaveValue('first second')
  })
})
