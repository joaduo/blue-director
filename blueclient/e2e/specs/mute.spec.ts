/** Client-wide mute: a muted web client never produces reply audio —
 * voice-mode takes, foreign-sourced turns assigned to it and remote
 * `voice.button_press` takes alike — while recording/sending keeps
 * working. The push-to-talk button carries a speaker badge that both
 * shows and flips the setting; the composer gear menu exposes the
 * same flag as "Mute". Mic takes run on Chromium's fake capture
 * device and /agent/transcribe is faked. */
import type { Page } from '@playwright/test'
import { test, expect } from '../fixtures'
import { api, openApp } from '../helpers'
import { agentMessage, queuedText, speechClientId, speechRecords } from '../speech'
import type { Bus } from '../bus'

const marker = () => crypto.randomUUID()
const primary = (page: Page) => page.getByTestId('voice-primary')
const speakerToggle = (page: Page) => page.getByTestId('speaker-toggle')
const enqueues = async (page: Page) =>
  (await speechRecords(page)).filter((r) => r.event === 'enqueue')

test.use({
  launchOptions: {
    args: [
      '--use-fake-device-for-media-stream',
      '--use-fake-ui-for-media-stream',
    ],
  },
  permissions: ['microphone'],
})

/** A stored notice emitted after the turn — proves the client
 * consumed the events before it. */
async function barrier(page: Page, bus: Bus) {
  const text = `barrier-${marker()}`
  bus.emit('notice', { text })
  await expect(page.getByText(text, { exact: true })).toBeVisible()
}

test.describe('client mute', () => {
  test.beforeEach(async ({ page, speech }) => {
    void speech
    await api.newConversation(`Mute ${marker()}`)
    await page.route(/\/agent\/transcribe/, (route) =>
      route.fulfill({
        json: { transcript: `dictated ${marker()}`, language: 'en', forwarded: false },
      })
    )
    await page.addInitScript(() => {
      localStorage.setItem(
        'blueclient.settings',
        JSON.stringify({
          autoSpeak: false,
          autoSendMic: false,
          voiceMode: false,
          handsFree: false,
          speakLastOnly: false,
          silenceThreshold: 1,
          trimSilences: false,
        })
      )
    })
    await openApp(page)
    // The WS hello lands with the snapshot-driven history request —
    // speechClientId throws until it is observed.
    await expect
      .poll(() => page.evaluate(() => window.__speech.historyRequests))
      .toBeGreaterThanOrEqual(1)
    await expect.poll(() => speechClientId(page)).toBeTruthy()
  })

  test('a muted voice-mode take is sent but never spoken @fast', async ({
    page,
  }) => {
    await page.getByTitle(/^Voice mode/).click()
    await expect(speakerToggle(page)).toHaveAttribute('title', /^Muted — /)
    await primary(page).click()
    await expect(primary(page)).toHaveAttribute('title', /^Recording/)
    await page.waitForTimeout(800)
    await primary(page).click()

    // The take transcribed and ran (user bubble + echo reply), muted.
    const bubbles = page.locator('.whitespace-pre-wrap')
    await expect(bubbles).toHaveCount(2)
    await expect(primary(page)).toHaveAttribute('title', /^Tap to talk/, {
      timeout: 10_000,
    })
    expect(await queuedText(page)).toBe('')
    expect(await enqueues(page)).toHaveLength(0)
  })

  test('a foreign turn assigned to a muted client stays silent @fast', async ({
    page,
    bus,
  }) => {
    const id = marker()
    const text = `Foreign reply ${marker()}.`
    bus.emit('speech_assign', {
      turn_id: id,
      target: speechClientId(page),
      source: 'voice-server',
      source_kind: 'user',
    })
    agentMessage(bus, { turn_id: id, source: 'voice-server', text })
    bus.emit('turn_end', { turn_id: id })
    await barrier(page, bus)

    await expect(page.getByText(text, { exact: true })).toBeVisible()
    expect(await queuedText(page)).toBe('')
    expect(await enqueues(page)).toHaveLength(0)
  })

  test('muting an ongoing turn cancels speech and blocks later chunks @fast', async ({ page, bus }) => {
    await page.getByTitle(/^Voice mode/).click()
    await speakerToggle(page).click()
    const id = marker()
    bus.emit('speech_assign', {
      turn_id: id,
      target: speechClientId(page),
      source: 'voice-server',
      source_kind: 'user',
    })
    agentMessage(bus, { turn_id: id, source: 'voice-server', text: 'First reply.' })
    await barrier(page, bus)
    expect(await enqueues(page)).toHaveLength(1)
    await page.evaluate(() => window.__speech.start())
    await expect.poll(() => page.evaluate(() => speechSynthesis.speaking)).toBe(true)

    await speakerToggle(page).click()
    await expect.poll(() => page.evaluate(() => speechSynthesis.speaking)).toBe(false)
    agentMessage(bus, { turn_id: id, source: 'voice-server', text: 'Later reply.', n: 1 })
    bus.emit('turn_end', { turn_id: id })
    await barrier(page, bus)
    expect(await enqueues(page)).toHaveLength(1)
  })

  test('a remote button take on a muted client is sent but silent @fast', async ({
    page,
    bus,
  }) => {
    // Take ends are routed by the active mode — enter voice mode so
    // the release sends (a release in text mode dictates at the
    // caret instead; see cross-mode-take.spec.ts).
    await page.getByTitle(/^Voice mode/).click()
    bus.emit('voice.button_press', { action: 'press' })
    await expect(primary(page)).toHaveAttribute('title', /^Recording/)
    await page.waitForTimeout(800)
    bus.emit('voice.button_press', { action: 'release' })

    const bubbles = page.locator('.whitespace-pre-wrap')
    await expect(bubbles).toHaveCount(2, { timeout: 10_000 })
    expect(await queuedText(page)).toBe('')
    expect(await enqueues(page)).toHaveLength(0)
  })

  test('the speaker badge shows the mute and flips it @fast', async ({
    page,
  }) => {
    await page.getByTitle(/^Voice mode/).click()
    await expect(speakerToggle(page)).toHaveAttribute('title', /^Muted — /)
    await speakerToggle(page).click()
    await expect(speakerToggle(page)).toHaveAttribute(
      'title',
      /^Speaker on — /
    )

    // Unmuted: the same take now queues its reply for speech.
    await primary(page).click()
    await expect(primary(page)).toHaveAttribute('title', /^Recording/)
    await page.waitForTimeout(800)
    await primary(page).click()
    await expect.poll(() => queuedText(page)).not.toBe('')
    await expect(speakerToggle(page)).toHaveAttribute(
      'title',
      /^Speaker on — /
    )
  })

  test('the composer gear menu exposes Mute with a check @fast', async ({
    page,
  }) => {
    await page.getByTitle(/^Composer options/).click()
    const muteRow = page.getByTitle(/^Mute this client/)
    await expect(muteRow).toBeVisible()
    await expect(muteRow.locator('svg.text-sky-400')).toHaveCount(1)
    await muteRow.click() // unmute
    await expect(muteRow.locator('svg.text-sky-400')).toHaveCount(0)
    await page.locator('div.fixed.inset-0').click() // dismiss the menu

    await page.getByTitle(/^Voice mode/).click()
    await expect(speakerToggle(page)).toHaveAttribute(
      'title',
      /^Speaker on — /
    )
  })
})
