/** Speech gate: while a web-mic take records, agent speech must not
 * reach speechSynthesis (it would bleed into the open mic) — it is
 * held and plays once the take ends. Drives the real mic button on
 * Chromium's fake capture device; /agent/transcribe is faked. */
import type { Page } from '@playwright/test'
import { test, expect } from '../fixtures'
import { api, openApp } from '../helpers'
import { agentMessage, queuedText, speechClientId, speechRecords } from '../speech'
import type { Bus } from '../bus'

const marker = () => crypto.randomUUID()
const micButton = (page: Page) => page.getByTitle(/^Record voice message/)
const stopButton = (page: Page) => page.getByTitle(/^Stop recording/)

// File-level: launchOptions force a fresh worker.
test.use({
  launchOptions: {
    args: [
      '--use-fake-device-for-media-stream',
      '--use-fake-ui-for-media-stream',
    ],
  },
  permissions: ['microphone'],
})

/** Emit a full reply turn targeted at this client, then wait until the
 * UI has consumed it (a notice emitted after it is rendered). */
async function reply(page: Page, bus: Bus, text: string) {
  const id = marker()
  bus.emit('speech_assign', {
    turn_id: id,
    target: speechClientId(page),
    source: 'e2e-speech',
    source_kind: 'user',
  })
  agentMessage(bus, { turn_id: id, text })
  bus.emit('turn_end', { turn_id: id })
  const barrier = `barrier-${marker()}`
  bus.emit('notice', { text: barrier })
  await expect(page.getByText(barrier, { exact: true })).toBeVisible()
}

async function startTake(page: Page) {
  await micButton(page).click()
  await expect(stopButton(page)).toBeVisible()
}

async function endTake(page: Page) {
  await page.waitForTimeout(300)
  await stopButton(page).click()
  await expect(micButton(page)).toBeEnabled()
}

const records = async (page: Page) => (await speechRecords(page)).length

test.describe('speech gate while recording', () => {
  test.beforeEach(async ({ page, speech }) => {
    void speech
    await api.newConversation(`Speech gate ${marker()}`)
    await page.route(/\/agent\/transcribe/, (route) =>
      route.fulfill({ json: { transcript: 'dictated', language: 'en', forwarded: false } })
    )
    await page.addInitScript(() => {
      localStorage.setItem(
        'blueclient.settings',
        JSON.stringify({
          autoSpeak: true,
          autoSendMic: false,
          voiceMode: false,
          handsFree: false,
          speakLastOnly: true,
          silenceThreshold: 1,
          trimSilences: false,
        })
      )
    })
    await openApp(page)
    await expect.poll(() => speechClientId(page)).toBeTruthy()
  })

  test('a reply arriving mid-take plays only after the take ends @fast', async ({ page, bus }) => {
    await startTake(page)
    const before = await records(page)
    const text = 'Held reply marker.'
    await reply(page, bus, text)
    expect((await speechRecords(page)).slice(before)).toEqual([])
    await endTake(page)
    await expect.poll(() => queuedText(page)).toBe(text)
  })

  test('a reply already playing is cut when the take starts', async ({ page, bus }) => {
    const text = 'Playing reply marker.'
    await reply(page, bus, text)
    await expect.poll(() => queuedText(page)).toBe(text)
    await page.evaluate(() => window.__speech.start())
    await expect(page.getByTitle('Stop speaking', { exact: true }).first()).toBeVisible()
    const before = await records(page)
    await startTake(page)
    const after = (await speechRecords(page)).slice(before)
    expect(after.some((r) => r.event === 'cancel')).toBe(true)
    expect(after.some((r) => r.event === 'enqueue')).toBe(false)
    await expect(page.getByTitle('Stop speaking', { exact: true })).toHaveCount(0)
    await endTake(page)
  })

  test('two replies during one take: the last one plays on release', async ({ page, bus }) => {
    await startTake(page)
    const before = await records(page)
    await reply(page, bus, 'First held reply.')
    await reply(page, bus, 'Second held reply.')
    expect((await speechRecords(page)).slice(before)).toEqual([])
    await endTake(page)
    await expect.poll(async () =>
      (await speechRecords(page)).slice(before).filter((r) => r.event === 'enqueue').map((r) => r.text)
    ).toEqual(['Second held reply.'])
  })
})
