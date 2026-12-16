import { test as base } from '@playwright/test'
import { Bus } from './bus'
import { installSpeech, speechRecords } from './speech'

export { expect } from '@playwright/test'

/** `bus` — a WS injector hello'd as the voice server (`client:
 * "voice"`), the most capable producer: it can `emit` arbitrary
 * events and `prompt` on behalf of another client (the
 * /transcribe?forward=1 path). Tests needing a plain web peer should
 * open their own `Bus.connect({client: "web"})`. */
export const test = base.extend<{ bus: Bus; speech: void }>({
  speech: async ({ page }, use, info) => {
    await installSpeech(page)
    const frames: { direction: string; payload: string }[] = []
    page.on('websocket', (ws) => {
      ws.on('framesent', (f) => frames.push({ direction: 'sent', payload: String(f.payload) }))
      ws.on('framereceived', (f) => frames.push({ direction: 'received', payload: String(f.payload) }))
    })
    await use()
    if (info.status !== info.expectedStatus && !page.isClosed()) {
      await info.attach('speech-timeline', {
        body: JSON.stringify(await speechRecords(page), null, 2),
        contentType: 'application/json',
      })
      await info.attach('speech-bus-frames', {
        body: JSON.stringify(frames, null, 2),
        contentType: 'application/json',
      })
    }
  },
  bus: async ({}, use) => {
    const bus = await Bus.connect({
      client: 'voice',
      client_id: 'voice-server',
    })
    await use(bus)
    bus.close()
  },
})
