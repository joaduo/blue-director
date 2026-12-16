import { test, expect } from '../fixtures'
import { api, sendButton } from '../helpers'
import {
  agentBubble,
  agentMessage,
  barrier,
  drain,
  navigateReady,
  queuedText,
  speechClientId,
} from '../speech'

const marker = () => crypto.randomUUID()

/** Pending speech: reply events that beat their `speech_assign` are
 * held raw until it lands — the assign then decides for-us /
 * not-for-us (docs/reference/event-bus.md). These pin the edges the
 * live-store split must preserve: late assigns, interrupted turns
 * and speakLastOnly during the replay. */
test.describe('pending speech edges', () => {
  test.beforeEach(async ({ page, speech }) => {
    void speech
    await api.newConversation(`PendingSpeech ${marker()}`)
    await page.addInitScript(() => {
      if (!localStorage.getItem('blueclient.settings')) {
        localStorage.setItem('blueclient.settings', JSON.stringify({ autoSpeak: true, voiceMode: false, handsFree: false, speakLastOnly: false }))
      }
    })
    await navigateReady(page)
    await expect(sendButton(page)).toBeVisible()
  })

  for (const last of [true, false]) {
    test(`held events replay once a late assign lands (speakLastOnly=${last}) @fast`, async ({ page, bus }) => {
      await page.evaluate((value) => {
        const saved = JSON.parse(localStorage.getItem('blueclient.settings')!)
        localStorage.setItem('blueclient.settings', JSON.stringify({ ...saved, speakLastOnly: value }))
      }, last)
      await navigateReady(page, true)
      const id = marker()
      const first = `first held ${marker()}`
      const second = `second held ${marker()}`
      // The turn opens live, then both replies land with no assign.
      bus.emit('user_message', { turn_id: id, source: 'e2e-speech', text: 'held turn' })
      agentMessage(bus, { turn_id: id, text: first, n: 0 })
      agentMessage(bus, { turn_id: id, text: second, n: 1 })
      bus.emit('turn_end', { turn_id: id })
      await barrier(page, bus)
      await expect(agentBubble(page, first)).toBeVisible()
      await expect(agentBubble(page, second)).toBeVisible()
      expect(await queuedText(page)).toBe('')
      // The late assign resolves the turn — the held events replay
      // in order; last-message mode keeps only the final reply.
      bus.emit('speech_assign', { turn_id: id, target: speechClientId(page), source: 'e2e-speech', source_kind: 'user' })
      const spoken = last ? second : `${first} ${second}`
      await expect.poll(() => queuedText(page)).toBe(spoken)
      await drain(page, last ? [second] : [first, second])
    })
  }

  test('an interrupted turn drops its held speech when the assign lands late @fast', async ({ page, bus }) => {
    const id = marker()
    const text = `held then interrupted ${marker()}`
    bus.emit('user_message', { turn_id: id, source: 'e2e-speech', text: 'interrupted turn' })
    bus.emit('agent_chunk', { turn_id: id, source: 'e2e-speech', text: `${text} ` })
    agentMessage(bus, { turn_id: id, text })
    bus.emit('turn_end', { turn_id: id, interrupted: true })
    await barrier(page, bus)
    // The late assign resolves the turn — replay mirrors the live
    // path: the held message still queues (an interruption drops
    // only the unflushed tail, empty once the message landed).
    bus.emit('speech_assign', { turn_id: id, target: speechClientId(page), source: 'e2e-speech', source_kind: 'user' })
    await barrier(page, bus)
    expect(await queuedText(page)).toBe(text)
    await drain(page, text)
  })

  test('an interrupted turn drops its held speech entirely in last-message mode @fast', async ({ page, bus }) => {
    await page.evaluate(() => {
      const saved = JSON.parse(localStorage.getItem('blueclient.settings')!)
      localStorage.setItem('blueclient.settings', JSON.stringify({ ...saved, speakLastOnly: true }))
    })
    await navigateReady(page, true)
    const id = marker()
    const text = `interrupted last ${marker()}`
    bus.emit('user_message', { turn_id: id, source: 'e2e-speech', text: 'interrupted turn' })
    agentMessage(bus, { turn_id: id, text })
    bus.emit('turn_end', { turn_id: id, interrupted: true })
    await barrier(page, bus)
    bus.emit('speech_assign', { turn_id: id, target: speechClientId(page), source: 'e2e-speech', source_kind: 'user' })
    await barrier(page, bus)
    // Last-only speech lives in the tail flush the interruption drops —
    // nothing is ever spoken.
    expect(await queuedText(page)).toBe('')
    await expect(page.getByTitle('Stop speaking', { exact: true })).toHaveCount(0)
  })

  test('a late assign for another renderer drops the held reply @fast', async ({ page, bus }) => {
    const id = marker()
    const text = `held for someone else ${marker()}`
    bus.emit('user_message', { turn_id: id, source: 'e2e-speech', text: 'foreign turn' })
    agentMessage(bus, { turn_id: id, text })
    bus.emit('turn_end', { turn_id: id })
    await barrier(page, bus)
    await expect(agentBubble(page, text)).toBeVisible()
    bus.emit('speech_assign', { turn_id: id, target: 'voice-server', source: 'e2e-speech', source_kind: 'user' })
    await barrier(page, bus)
    expect(await queuedText(page)).toBe('')
    await expect(page.getByTitle('Stop speaking', { exact: true })).toHaveCount(0)
  })
})
