/** Cross-mode takes: a recording survives the voice ↔ text switch —
 * the recorder is app-global and the mode active when the take ENDS
 * owns the transcript (text → dictation at the caret; voice → sent
 * as a voice take). Mic is Chromium's fake capture device;
 * /agent/transcribe is faked per test. The hardware-button path is
 * driven through the `bus` fixture (`voice.button_press`). */
import type { Page } from '@playwright/test'
import { test, expect } from '../fixtures'
import { composer, openApp } from '../helpers'

const stamp = () => `e2e-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`
const primary = (page: Page) => page.getByTestId('voice-primary')
const micButton = (page: Page) => page.getByTitle(/^Record voice message/)
const stopButton = (page: Page) => page.getByTitle(/^Stop recording/)
const cancelButton = (page: Page) => page.getByTitle(/^Cancel recording/)
const toText = (page: Page) =>
  page.getByTitle(/^Text mode — back to the keyboard composer/)
const toVoice = (page: Page) => page.getByTitle(/^Voice mode — big push-to-talk/)

test.use({
  launchOptions: {
    args: [
      '--use-fake-device-for-media-stream',
      '--use-fake-ui-for-media-stream',
    ],
  },
  permissions: ['microphone'],
})

function seed(page: Page, voiceMode: boolean) {
  return page.addInitScript((vm) => {
    localStorage.setItem(
      'blueclient.settings',
      JSON.stringify({
        voiceMode: vm,
        handsFree: false,
        muted: true,
        autoSpeak: false,
        autoSendMic: false,
        silenceThreshold: 1,
        trimSilences: false,
      })
    )
  }, voiceMode)
}

test.describe('cross-mode take', () => {
  test('voice-started take keeps recording into text mode and dictates at the caret @fast', async ({
    page,
  }) => {
    const text = `cross ${stamp()}`
    await seed(page, true)
    await page.route(/\/agent\/transcribe/, (route) =>
      route.fulfill({
        json: { transcript: text, language: 'en', forwarded: false },
      })
    )
    await openApp(page)
    await primary(page).click()
    await expect(primary(page)).toHaveAttribute(
      'title',
      /Recording|Listening/
    )
    await page.waitForTimeout(700)

    // The switch must not kill the take: the composer's mic button
    // shows the in-flight recording (stop + cancel affordances).
    await toText(page).click()
    await expect(stopButton(page)).toBeVisible()
    await expect(cancelButton(page)).toBeVisible()

    const box = composer(page)
    await box.fill('note:')
    await box.evaluate((el: HTMLTextAreaElement) =>
      el.setSelectionRange(5, 5)
    )
    await stopButton(page).click()
    await expect(box).toHaveValue(`note: ${text}`)
  })

  test('dictation started in text mode and ended on the big button sends as a voice take', async ({
    page,
  }) => {
    const text = `cross-send ${stamp()}`
    await seed(page, false)
    // Voice-mode end → forwardTake (?forward=1); a 200 fallback keeps
    // the dispatch client-side: transcript sent as an own prompt.
    let upload: import('@playwright/test').Request | null = null
    await page.route(/\/agent\/transcribe/, (route) => {
      upload = route.request()
      return route.fulfill({
        json: { forwarded: false, transcript: text, language: 'en' },
      })
    })
    await openApp(page)
    await micButton(page).click()
    await expect(stopButton(page)).toBeVisible()
    await page.waitForTimeout(700)

    await toVoice(page).click()
    await expect(primary(page)).toHaveAttribute('title', /Recording/)
    await primary(page).click()

    await expect.poll(() => upload).not.toBeNull()
    expect(new URL(upload!.url()).searchParams.get('forward')).toBe('1')
    // Sent as a real prompt — user bubble + echo reply.
    await expect(page.getByText(text, { exact: true })).toHaveCount(2)
  })

  test('a hardware-button release in text mode lands the take as dictation (routed finish)', async ({
    page,
    bus,
  }) => {
    const text = `routed ${stamp()}`
    await seed(page, true)
    await page.route(/\/agent\/transcribe/, (route) =>
      route.fulfill({
        json: { transcript: text, language: 'en', forwarded: false },
      })
    )
    await openApp(page)
    await primary(page).click()
    await expect(primary(page)).toHaveAttribute(
      'title',
      /Recording|Listening/
    )
    await page.waitForTimeout(700)

    await toText(page).click()
    await expect(stopButton(page)).toBeVisible()
    // The release reaches the take store directly: text mode is
    // active, so finish routes to dictation — no forward=1 upload.
    bus.emit('voice.button_press', { action: 'release' })
    await expect(composer(page)).toHaveValue(text)
  })

  test('cancel in text mode discards a voice-started take', async ({
    page,
  }) => {
    await seed(page, true)
    await openApp(page)
    await primary(page).click()
    await expect(primary(page)).toHaveAttribute(
      'title',
      /Recording|Listening/
    )
    await toText(page).click()
    await cancelButton(page).click()
    await expect(stopButton(page)).toHaveCount(0)
    await expect(cancelButton(page)).toHaveCount(0)
    await expect(micButton(page)).toBeVisible()
  })
})
