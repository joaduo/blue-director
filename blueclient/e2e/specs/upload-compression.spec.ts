/** Mic upload format: the network saver ships the browser's native
 * MediaRecorder Opus blob at the chosen bitrate; off, the trimmed PCM
 * goes up as WAV. A take the server's VAD gate judges silent
 * (`speech_detected: false`) is treated like local silence. Drives
 * the composer mic on Chromium's fake capture device;
 * /agent/transcribe is faked per test. */
import type { Page, Request } from '@playwright/test'
import { test, expect } from '../fixtures'
import { composer, openApp } from '../helpers'

const micButton = (page: Page) => page.getByTitle(/^Record voice message/)
const stopButton = (page: Page) => page.getByTitle(/^Stop recording/)

test.use({
  launchOptions: {
    args: [
      '--use-fake-device-for-media-stream',
      '--use-fake-ui-for-media-stream',
    ],
  },
  permissions: ['microphone'],
})

async function boot(page: Page, settings: Record<string, unknown>) {
  await page.addInitScript((s) => {
    localStorage.setItem(
      'blueclient.settings',
      JSON.stringify({
        autoSendMic: false,
        voiceMode: false,
        silenceThreshold: 1,
        ...s,
      })
    )
    // Record the options every MediaRecorder is built with.
    const Orig = window.MediaRecorder
    const seen: unknown[] = []
    ;(window as unknown as { __recOpts: unknown[] }).__recOpts = seen
    class Spy extends Orig {
      constructor(stream: MediaStream, opts?: MediaRecorderOptions) {
        seen.push(opts ?? null)
        super(stream, opts)
      }
    }
    window.MediaRecorder = Spy as typeof MediaRecorder
  }, settings)
  await openApp(page)
}

async function record(
  page: Page,
  reply: Record<string, unknown> = {
    transcript: 'hello',
    language: 'en',
    forwarded: false,
  }
): Promise<Request> {
  let upload: Request | null = null
  await page.route(/\/agent\/transcribe/, (route) => {
    upload = route.request()
    return route.fulfill({ json: reply })
  })
  await micButton(page).click()
  await expect(stopButton(page)).toBeVisible()
  await page.waitForTimeout(800)
  await stopButton(page).click()
  await expect(micButton(page)).toBeEnabled()
  await expect.poll(() => upload).not.toBeNull()
  return upload!
}

test.describe('mic upload compression', () => {
  test('network saver uploads native Opus at the chosen bitrate @fast', async ({ page }) => {
    await boot(page, {
      compressUpload: true,
      uploadBitrateKbps: 16,
      trimSilences: true,
    })
    const req = await record(page)
    expect(req.headers()['content-type']).toMatch(/^audio\/(webm|ogg).*opus/)
    const body = req.postDataBuffer()!
    expect(body.length).toBeGreaterThan(0)
    expect(body.subarray(0, 4).toString('latin1')).not.toBe('RIFF')
    const opts = await page.evaluate(
      () => (window as unknown as { __recOpts: unknown[] }).__recOpts
    )
    expect(opts).toContainEqual(
      expect.objectContaining({ audioBitsPerSecond: 16000 })
    )
  })

  test('saver off ships the trimmed take as WAV', async ({ page }) => {
    await boot(page, { compressUpload: false, trimSilences: true })
    const req = await record(page)
    expect(req.headers()['content-type']).toBe('audio/wav')
    expect(req.postDataBuffer()!.subarray(0, 4).toString('latin1')).toBe(
      'RIFF'
    )
  })

  test('server-judged silence inserts nothing', async ({ page }) => {
    await boot(page, { compressUpload: true, trimSilences: false })
    const box = composer(page)
    await box.fill('draft')
    await record(page, {
      // Whisper never ran — a hallucination here must not land.
      transcript: 'Thanks for watching!',
      language: null,
      forwarded: false,
      speech_detected: false,
      speech_ms: 0,
      total_ms: 800,
      segments: [],
    })
    await expect(box).toHaveValue('draft')
  })
})
