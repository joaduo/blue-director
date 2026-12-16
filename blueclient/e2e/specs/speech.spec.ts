import type { Page } from '@playwright/test'
import { test, expect } from '../fixtures'
import { api, busDot, send, sendButton, activeConv } from '../helpers'
import {
  agentBubble,
  agentMessage,
  barrier,
  drain,
  journalMessage,
  navigateReady,
  queuedText,
  speechClientId,
  speechRecords,
} from '../speech'
import type { Bus } from '../bus'

const marker = () => crypto.randomUUID()

async function injected(
  page: Page,
  bus: Bus,
  messages: string[],
  chunks: boolean | boolean[] = true,
  target?: string,
  sourceKind = 'user'
) {
  const id = marker()
  const clientId = speechClientId(page)
  bus.emit('speech_assign', { turn_id: id, target: target ?? clientId, source: 'e2e-speech', source_kind: sourceKind })
  for (const [index, text] of messages.entries()) {
    if (Array.isArray(chunks) ? chunks[index] : chunks) {
      const middle = Math.floor(text.length / 2)
      for (const delta of [text.slice(0, middle), text.slice(middle)]) {
        bus.emit('agent_chunk', { turn_id: id, source: 'e2e-speech', text: delta })
      }
    }
    // `agent_message` record (speech) + the stored journal frame the
    // stage renders.
    agentMessage(bus, { turn_id: id, text })
  }
  bus.emit('turn_end', { turn_id: id })
  await barrier(page, bus)
}

/** Hold the next history request(s) of the REST range endpoint until
 * `release()`; `edit` may add events to the held response. */
async function holdHistory(page: Page, edit?: (json: { events: Record<string, unknown>[] }) => void) {
  let release!: () => void
  const gate = new Promise<void>((resolve) => { release = resolve })
  let captured!: () => void
  const ready = new Promise<void>((resolve) => { captured = resolve })
  let holding = true
  // Two stores fetch history — chat's records and the stage's journal
  // tail — so the injected events must reach both responses; later
  // fetches (a conversation switch) pass through unedited.
  let editable = 2
  await page.route(/\/agent\/conversations\/[^/]+\/events/, async (route) => {
    if (!holding) {
      if (!edit || editable <= 0) return route.continue()
      editable--
      const response = await route.fetch()
      const json = await response.json()
      edit(json)
      return route.fulfill({ status: 200, json })
    }
    holding = false
    const response = await route.fetch()
    const json = await response.json()
    if (edit && editable-- > 0) edit(json)
    captured()
    await gate
    await route.fulfill({ status: 200, json })
  })
  return { release, ready }
}

test.describe('speech regression', () => {
  test.beforeEach(async ({ page, speech }) => {
    void speech
    await api.newConversation(`Speech ${marker()}`)
    await page.addInitScript(() => {
      if (!localStorage.getItem('blueclient.settings')) {
        localStorage.setItem('blueclient.settings', JSON.stringify({ autoSpeak: true, voiceMode: false, handsFree: false, speakLastOnly: false }))
      }
    })
    await navigateReady(page)
    await expect(sendButton(page)).toBeVisible()
  })

  test('three composer turns speak only their own reply', async ({ page }) => {
    const texts = ['First reply marker.', 'Second reply marker.', 'Third reply marker.']
    const expected: string[] = []
    for (const text of texts) {
      await send(page, text)
      await expect(agentBubble(page, text)).toBeVisible()
      await expect(sendButton(page)).toBeVisible()
      expected.push(text)
      await expect.poll(() => queuedText(page)).toBe(expected.join(' '))
      await drain(page, text)
    }
  })

  test('short final-buffer speech highlights the current bubble', async ({ page, bus }) => {
    const text = 'Short reply.'
    await injected(page, bus, [text])
    await expect.poll(() => queuedText(page)).toBe(text)
    await drain(page, text)
  })

  test('streamed sentence is spoken before the final message without duplication', async ({ page, bus }) => {
    const id = marker()
    const target = speechClientId(page)
    const text = 'A streaming sentence. '
    bus.emit('speech_assign', { turn_id: id, target })
    bus.emit('agent_chunk', { turn_id: id, source: 'e2e-speech', text })
    await expect.poll(() => queuedText(page)).toBe(text.trim())
    agentMessage(bus, { turn_id: id, text: text.trim() })
    bus.emit('turn_end', { turn_id: id })
    const barrier = marker()
    bus.emit('notice', { text: barrier })
    await expect(page.getByText(barrier, { exact: true })).toBeVisible()
    expect(await queuedText(page)).toBe(text.trim())
    await drain(page, text.trim())
  })

  test('a __QUIET__ reply renders but is never spoken', async ({ page }) => {
    // Echo backend replies verbatim: the server classifies the reply.
    const body = `quiet note ${marker()}`
    await send(page, `__QUIET__ ${body}`)
    const bubble = agentBubble(page, body)
    await expect(bubble).toBeVisible()
    await expect(bubble.getByTitle(/^Quiet message/)).toHaveCount(1)
    await expect(sendButton(page)).toBeVisible()
    await send(page, 'Loud reply after quiet.')
    await expect(agentBubble(page, 'Loud reply after quiet.')).toBeVisible()
    await expect.poll(() => queuedText(page)).toBe('Loud reply after quiet.')
  })

  test('quiet messages and a leaked bare sentinel stay silent', async ({ page, bus }) => {
    const id = marker()
    const note = `flagged ${marker()}`
    bus.emit('speech_assign', { turn_id: id, target: speechClientId(page), source: 'e2e-speech', source_kind: 'user' })
    agentMessage(bus, { turn_id: id, text: note, quiet: true, n: 0 })
    agentMessage(bus, { turn_id: id, text: '__QUIET__', n: 1 })
    agentMessage(bus, { turn_id: id, text: 'Spoken one.', n: 2 })
    bus.emit('turn_end', { turn_id: id })
    await barrier(page, bus)
    await expect(agentBubble(page, note)).toBeVisible()
    await expect(page.getByText('__QUIET__')).toHaveCount(0)
    await expect.poll(() => queuedText(page)).toBe('Spoken one.')
  })

  test('complete reply without deltas is spoken once', async ({ page, bus }) => {
    await injected(page, bus, ['Complete reply without deltas.'], false)
    await expect.poll(() => queuedText(page)).toBe('Complete reply without deltas.')
  })

  test('markdown is cleaned before reaching speechSynthesis', async ({ page, bus }) => {
    const text = 'Run `npm test` **now**.\n```sh\nnpm run build\n```\nSee [docs](https://example.com) _please_.'
    await injected(page, bus, [text])
    await expect.poll(() => queuedText(page)).toBe('Run npm test now. code omitted. See docs please.')
    const spoken = (await speechRecords(page)).map((r) => r.text ?? '').join(' ')
    expect(spoken).not.toMatch(/[`*_[\]]|npm run build|https/)
  })

  for (const last of [true, false]) {
    test(`multiple messages respect speakLastOnly=${last}`, async ({ page, bus }) => {
      await page.evaluate((value) => {
        const saved = JSON.parse(localStorage.getItem('blueclient.settings')!)
        localStorage.setItem('blueclient.settings', JSON.stringify({ ...saved, speakLastOnly: value }))
      }, last)
      await navigateReady(page, true)
      await expect(sendButton(page)).toBeVisible()
      const messages = ['Earlier message.', 'Final message.']
      await injected(page, bus, messages)
      await expect.poll(() => queuedText(page)).toBe(last ? messages[1] : messages.join(' '))
      await drain(page, last ? [messages[1]!] : messages)
    })

    for (const streamedFirst of [true, false]) {
      test(`mixed delivery resets message coverage: last=${last}, streamedFirst=${streamedFirst}`, async ({ page, bus }) => {
        await page.evaluate((value) => {
          const saved = JSON.parse(localStorage.getItem('blueclient.settings')!)
          localStorage.setItem('blueclient.settings', JSON.stringify({ ...saved, speakLastOnly: value }))
        }, last)
        await navigateReady(page, true)
        const messages = ['Mixed first reply.', 'Mixed final reply.']
        await injected(page, bus, messages, [streamedFirst, !streamedFirst])
        const spoken = last ? [messages[1]!] : messages
        await expect.poll(() => queuedText(page)).toBe(spoken.join(' '))
        await drain(page, spoken)
      })
    }
  }

  test('another renderer assignment stays silent', async ({ page, bus }) => {
    await injected(page, bus, ['Not for this browser.'], true, 'voice-server')
    expect(await queuedText(page)).toBe('')
    await expect(page.getByTitle('Stop speaking', { exact: true })).toHaveCount(0)
  })

  test('reload keeps old history silent and speaks only the next reply', async ({ page }) => {
    const previous: string[] = []
    for (const text of ['History one.', 'History two.']) {
      await send(page, text)
      await expect(agentBubble(page, text)).toBeVisible()
      await expect(sendButton(page)).toBeVisible()
      previous.push(text)
      await expect.poll(() => queuedText(page)).toBe(previous.join(' '))
      await drain(page, text)
    }
    await navigateReady(page, true)
    await expect(agentBubble(page, 'History two.')).toBeVisible()
    await send(page, 'New reply only.')
    await expect(agentBubble(page, 'New reply only.')).toBeVisible()
    await expect(sendButton(page)).toBeVisible()
    await expect.poll(() => queuedText(page)).toBe('New reply only.')
    await drain(page, 'New reply only.')
  })

  test('queuing the next message does not steal the active indicator', async ({ page, bus }) => {
    const id = marker()
    const first = 'First active sentence.'
    const second = 'Second queued sentence.'
    bus.emit('speech_assign', { turn_id: id, target: speechClientId(page) })
    bus.emit('agent_chunk', { turn_id: id, source: 'e2e-speech', text: `${first} ` })
    journalMessage(bus, id, first)
    await expect.poll(() => queuedText(page)).toBe(first)
    await page.evaluate(() => window.__speech.start())
    await expect.poll(async () => (await speechRecords(page)).filter((r) => r.event === 'start').length).toBe(1)
    await expect(agentBubble(page, first).getByTitle('Stop speaking', { exact: true })).toHaveCount(1)
    bus.emit('agent_message', { turn_id: id, source: 'e2e-speech', text: first })
    agentMessage(bus, { turn_id: id, text: second })
    bus.emit('turn_end', { turn_id: id })
    await expect.poll(() => queuedText(page)).toBe(`${first} ${second}`)
    await expect(agentBubble(page, first).getByTitle('Stop speaking', { exact: true })).toHaveCount(1)
    await expect(agentBubble(page, second).getByTitle('Stop speaking', { exact: true })).toHaveCount(0)
    await page.evaluate(() => window.__speech.finish())
    await expect.poll(async () => (await speechRecords(page)).filter((r) => r.event === 'end').length).toBe(1)
    await drain(page, second)
  })

  test('speech errors and stop clear the indicator without poisoning the next queue', async ({ page, bus }) => {
    await injected(page, bus, ['Reply with a speech error.'], false)
    await page.evaluate(() => window.__speech.start())
    await expect.poll(async () => (await speechRecords(page)).filter((r) => r.event === 'start').length).toBe(1)
    await page.evaluate(() => window.__speech.finish(true))
    await expect.poll(async () => (await speechRecords(page)).filter((r) => r.event === 'error').length).toBe(1)
    await expect(page.getByTitle('Stop speaking', { exact: true })).toHaveCount(0)
    await injected(page, bus, ['Reply to stop.'], false)
    await page.evaluate(() => window.__speech.start())
    await expect.poll(async () => (await speechRecords(page)).filter((r) => r.event === 'start').length).toBe(2)
    bus.emit('voice.speak_stop')
    await expect.poll(async () => (await speechRecords(page)).filter((r) => r.event === 'error').length).toBe(2)
    await expect(page.getByTitle('Stop speaking', { exact: true })).toHaveCount(0)
    await injected(page, bus, ['Reply after stop.'], false)
    await page.evaluate(() => window.__speech.start())
    await expect.poll(async () => (await speechRecords(page)).filter((r) => r.event === 'start').length).toBe(3)
    await expect(agentBubble(page, 'Reply after stop.').getByTitle('Stop speaking', { exact: true })).toHaveCount(1)
    await page.evaluate(() => window.__speech.finish())
    await expect(page.getByTitle('Stop speaking', { exact: true })).toHaveCount(0)
  })

  test('live events wait for the history page and merge with it', async ({ page }) => {
    const old = `history-marker-${marker()}`
    const held = await holdHistory(page, (json) => {
      json.events.push({ id: 1, type: 'notice', text: old })
      json.events.sort((a, b) => Number(a.id) - Number(b.id))
    })
    try {
      await page.reload({ waitUntil: 'domcontentloaded' })
      await held.ready
      await expect(busDot(page)).toHaveAttribute('title', /connected/)
      const text = 'Reply while history is pending.'
      await send(page, text)
      // The reply is buffered until the page is applied…
      await expect(agentBubble(page, text)).toHaveCount(0)
      held.release()
      // …then both show, the reply once, spoken once.
      await expect(page.getByText(old, { exact: true })).toBeVisible()
      await expect(agentBubble(page, text)).toHaveCount(1)
      await expect.poll(() => queuedText(page)).toBe(text)
      await drain(page, text)
    } finally {
      held.release()
      await page.unrouteAll({ behavior: 'wait' })
    }
  })

  test('switching conversations drops the old page', async ({ page, bus }) => {
    const old = `old-conversation-${marker()}`
    const held = await holdHistory(page, (json) => {
      json.events.push({ id: 1, type: 'notice', text: old })
    })
    try {
      await page.reload({ waitUntil: 'domcontentloaded' })
      await held.ready
      await expect(busDot(page)).toHaveAttribute('title', /connected/)
      const switched = await api.newConversation(`Switched ${marker()}`)
      held.release()
      await page.getByTitle(/^Secretary — conversations/).click()
      await expect(activeConv(page, switched.ref)).toBeVisible()
      await page.getByTitle(/^Secretary — conversations/).click()
      await barrier(page, bus)
      await expect(page.getByText(old, { exact: true })).toHaveCount(0)
      const text = 'Reply in the new conversation.'
      await send(page, text)
      await expect(agentBubble(page, text)).toBeVisible()
      await expect.poll(() => queuedText(page)).toBe(text)
      await drain(page, text)
    } finally {
      held.release()
      await page.unrouteAll({ behavior: 'wait' })
    }
  })

  test('a turn open during the history load still streams and speaks once', async ({ page, bus }) => {
    const held = await holdHistory(page)
    try {
      await page.reload({ waitUntil: 'domcontentloaded' })
      await held.ready
      await expect(busDot(page)).toHaveAttribute('title', /connected/)
      const id = marker()
      const text = 'An open streaming sentence.'
      bus.emit('speech_assign', { turn_id: id, target: speechClientId(page), source: 'e2e-speech', source_kind: 'user' })
      bus.emit('agent_chunk', { turn_id: id, source: 'e2e-speech', text: `${text} ` })
      held.release()
      await expect.poll(() => queuedText(page)).toBe(text)
      agentMessage(bus, { turn_id: id, text })
      bus.emit('turn_end', { turn_id: id })
      await barrier(page, bus)
      expect(await queuedText(page)).toBe(text)
      await drain(page, text)
    } finally {
      held.release()
      await page.unrouteAll({ behavior: 'wait' })
    }
  })

  test('last-message mode waits for turn end across the history load', async ({ page, bus }) => {
    await page.evaluate(() => {
      const saved = JSON.parse(localStorage.getItem('blueclient.settings')!)
      localStorage.setItem('blueclient.settings', JSON.stringify({ ...saved, speakLastOnly: true }))
    })
    const held = await holdHistory(page)
    try {
      await page.reload({ waitUntil: 'domcontentloaded' })
      await held.ready
      await expect(busDot(page)).toHaveAttribute('title', /connected/)
      const id = marker()
      const text = 'Buffered until turn end.'
      bus.emit('speech_assign', { turn_id: id, target: speechClientId(page), source: 'e2e-speech', source_kind: 'user' })
      agentMessage(bus, { turn_id: id, text })
      held.release()
      await expect(agentBubble(page, text)).toBeVisible()
      expect(await queuedText(page)).toBe('')
      bus.emit('turn_end', { turn_id: id })
      await expect.poll(() => queuedText(page)).toBe(text)
      await drain(page, text)
    } finally {
      held.release()
      await page.unrouteAll({ behavior: 'wait' })
    }
  })

  test('a reply speaks even when the browser clock runs ahead', async ({ page, bus }) => {
    const id = marker()
    await page.clock.setSystemTime(Date.now() + 5000)
    const text = 'Complete reply, clock ahead.'
    bus.emit('speech_assign', { turn_id: id, target: speechClientId(page), source: 'e2e-speech', source_kind: 'user' })
    agentMessage(bus, { turn_id: id, text })
    bus.emit('turn_end', { turn_id: id })
    await expect.poll(() => queuedText(page)).toBe(text)
    await drain(page, text)
  })

  test('an orphan chunk waits for its complete message', async ({ page, bus }) => {
    // No speech_assign / user_message seen live: we joined mid-turn.
    const id = marker()
    bus.emit('agent_chunk', { turn_id: id, source: 'e2e-speech', text: 'half a sen' })
    await barrier(page, bus)
    await expect(page.getByText('half a sen', { exact: true })).toHaveCount(0)
    agentMessage(bus, { turn_id: id, text: 'Half a sentence, now whole.' })
    await expect(agentBubble(page, 'Half a sentence, now whole.')).toBeVisible()
    // Not assigned to us: shown, not spoken.
    expect(await queuedText(page)).toBe('')
  })

  test('automated replies speak by default', async ({ page, bus }) => {
    await injected(page, bus, ['An agent finished its plan.'], true, undefined, 'automation')
    await expect.poll(() => queuedText(page)).toBe('An agent finished its plan.')
    await drain(page, 'An agent finished its plan.')
  })

  test('automated replies stay silent when the setting is off', async ({ page, bus }) => {
    await page.evaluate(() => {
      const saved = JSON.parse(localStorage.getItem('blueclient.settings')!)
      localStorage.setItem('blueclient.settings', JSON.stringify({ ...saved, speakAutomated: false }))
    })
    await navigateReady(page, true)
    await injected(page, bus, ['Shown but not spoken.'], true, undefined, 'automation')
    await expect(agentBubble(page, 'Shown but not spoken.')).toBeVisible()
    expect(await queuedText(page)).toBe('')
  })

  test('a reply is spoken when the assignment lands late', async ({ page, bus }) => {
    const id = marker()
    const text = 'Reply ahead of its assignment.'
    agentMessage(bus, { turn_id: id, text })
    await barrier(page, bus)
    expect(await queuedText(page)).toBe('')
    bus.emit('speech_assign', { turn_id: id, target: speechClientId(page), source: 'e2e-speech', source_kind: 'user' })
    bus.emit('turn_end', { turn_id: id })
    await expect.poll(() => queuedText(page)).toBe(text)
    await drain(page, text)
  })

  test('a reply is spoken when the assignment lands after turn end', async ({ page, bus }) => {
    const id = marker()
    const text = 'Reply whose assign trailed the turn.'
    agentMessage(bus, { turn_id: id, text })
    bus.emit('turn_end', { turn_id: id })
    await barrier(page, bus)
    expect(await queuedText(page)).toBe('')
    bus.emit('speech_assign', { turn_id: id, target: speechClientId(page), source: 'e2e-speech', source_kind: 'user' })
    await expect.poll(() => queuedText(page)).toBe(text)
    await drain(page, text)
  })

  test('chunks streamed before the assignment are buffered and spoken', async ({ page, bus }) => {
    const id = marker()
    bus.emit('user_message', { turn_id: id, source: 'e2e-speech', text: 'late assign turn' })
    bus.emit('agent_chunk', { turn_id: id, source: 'e2e-speech', text: 'First part. ' })
    bus.emit('agent_chunk', { turn_id: id, source: 'e2e-speech', text: 'tail held for the assign' })
    await barrier(page, bus)
    expect(await queuedText(page)).toBe('')
    bus.emit('speech_assign', { turn_id: id, target: speechClientId(page), source: 'e2e-speech', source_kind: 'user' })
    agentMessage(bus, { turn_id: id, text: 'First part. tail held for the assign' })
    bus.emit('turn_end', { turn_id: id })
    const text = 'First part. tail held for the assign'
    await expect.poll(() => queuedText(page)).toBe(text)
    await drain(page, text)
  })

  test('a stalled queued utterance gets resume kicks', async ({ page, bus }) => {
    await injected(page, bus, ['Tail held by a stalled engine.'], false)
    await expect.poll(() => queuedText(page)).toBe('Tail held by a stalled engine.')
    // The fake engine never starts utterances on its own — the
    // watchdog must keep kicking resume() while nothing starts.
    const resumes = async () =>
      (await speechRecords(page)).filter((r) => r.event === 'resume').length
    const initial = await resumes()
    await expect.poll(resumes, { timeout: 6000 }).toBeGreaterThan(initial)
    await drain(page, 'Tail held by a stalled engine.')
  })

  for (const last of [true, false]) {
    test(`an automated reply queues behind in-flight speech (last=${last})`, async ({ page, bus }) => {
      await page.evaluate((value) => {
        const saved = JSON.parse(localStorage.getItem('blueclient.settings')!)
        localStorage.setItem('blueclient.settings', JSON.stringify({ ...saved, speakLastOnly: value }))
      }, last)
      await navigateReady(page, true)
      const first = 'Reply one sentence.'
      const notice = 'Notice reply text.'
      await injected(page, bus, [first])
      await page.evaluate(() => window.__speech.start())
      await expect.poll(async () => (await speechRecords(page)).filter((r) => r.event === 'start').length).toBe(1)
      // The automation turn must not cancel what is playing.
      await injected(page, bus, [notice], false, undefined, 'automation')
      await expect.poll(() => queuedText(page)).toBe(`${first} ${notice}`)
      expect((await speechRecords(page)).filter((r) => r.event === 'cancel')).toHaveLength(0)
      await page.evaluate(() => window.__speech.finish())
      await drain(page, [notice])
    })
  }

  test('message_end closes and speaks each message before the turn ends', async ({ page, bus }) => {
    const id = marker()
    const first = 'First complete message.'
    const second = 'Second complete message.'
    bus.emit('speech_assign', { turn_id: id, target: speechClientId(page), source: 'e2e-speech', source_kind: 'user' })
    bus.emit('agent_chunk', { turn_id: id, source: 'e2e-speech', text: 'First com' })
    bus.emit('agent_chunk', { turn_id: id, source: 'e2e-speech', text: 'plete message.' })
    bus.emit('message_end', { turn_id: id, n: 0, source: 'e2e-speech', text: first })
    journalMessage(bus, id, first)
    // The first bubble is done — no streaming cursor — and it is
    // already queued for speech while the turn keeps running.
    const firstBubble = agentBubble(page, first)
    await expect(firstBubble).toBeVisible()
    await expect(firstBubble.locator('span.animate-pulse')).toHaveCount(0)
    await expect.poll(() => queuedText(page)).toBe(first)
    // Its stored echo reconciles in place: no second bubble or reading.
    bus.emit('agent_message', { turn_id: id, n: 0, source: 'e2e-speech', text: first })
    bus.emit('agent_chunk', { turn_id: id, source: 'e2e-speech', text: second })
    bus.emit('message_end', { turn_id: id, n: 1, source: 'e2e-speech', text: second })
    journalMessage(bus, id, second)
    bus.emit('agent_message', { turn_id: id, n: 1, source: 'e2e-speech', text: second })
    bus.emit('turn_end', { turn_id: id })
    await barrier(page, bus)
    await expect(agentBubble(page, first)).toHaveCount(1)
    await expect(agentBubble(page, second)).toHaveCount(1)
    await expect(page.locator('span.animate-pulse')).toHaveCount(0)
    expect(await queuedText(page)).toBe(`${first} ${second}`)
    await drain(page, [first, second])
  })

  test('a boundary late of its catch-up echo renders the reply once', async ({ page, bus }) => {
    const id = marker()
    const text = 'Reply whose live boundary trailed its echo.'
    const held = await holdHistory(page, (json) => {
      const last = json.events.reduce((max, e) => Math.max(max, Number(e.id)), 0)
      // The real server stores both: the journal frames the stage
      // renders and the `agent_message` record the chat store uses to
      // reconcile a live boundary against its stored echo.
      json.events.push(
        { id: last + 1, type: 'journal', turn_id: id, source: 'e2e-speech', frame: { seq: 0, ts: 0, kind: 'message', data: { text } } },
        { id: last + 2, type: 'agent_message', turn_id: id, n: 0, source: 'e2e-speech', text },
        { id: last + 3, type: 'journal', turn_id: id, source: 'e2e-speech', frame: { seq: 1, ts: 0, kind: 'turn_result', data: { stop_reason: 'end_turn' } } },
      )
    })
    try {
      await page.reload({ waitUntil: 'domcontentloaded' })
      await held.ready
      await expect(busDot(page)).toHaveAttribute('title', /connected/)
      // Live side buffered while the history page (with the echo) applies.
      bus.emit('speech_assign', { turn_id: id, target: speechClientId(page), source: 'e2e-speech', source_kind: 'user' })
      bus.emit('agent_chunk', { turn_id: id, source: 'e2e-speech', text: 'Reply whose live bou' })
      bus.emit('message_end', { turn_id: id, n: 0, source: 'e2e-speech', text })
      held.release()
      // The echo rendered it; the boundary reconciles — one bubble,
      // the stray partial is dropped, nothing is queued for speech.
      await expect(agentBubble(page, text)).toHaveCount(1)
      await expect(page.getByText('Reply whose live bou', { exact: true })).toHaveCount(0)
      await expect(page.locator('span.animate-pulse')).toHaveCount(0)
      expect(await queuedText(page)).toBe('')
    } finally {
      held.release()
      await page.unrouteAll({ behavior: 'wait' })
    }
  })

  test('turn_end closes a stream left without a boundary', async ({ page, bus }) => {
    const id = marker()
    bus.emit('speech_assign', { turn_id: id, target: speechClientId(page), source: 'e2e-speech', source_kind: 'user' })
    bus.emit('agent_chunk', { turn_id: id, source: 'e2e-speech', text: 'dangling partial' })
    journalMessage(bus, id, 'dangling partial')
    bus.emit('turn_end', { turn_id: id, interrupted: true })
    await barrier(page, bus)
    const bubble = agentBubble(page, 'dangling partial')
    await expect(bubble).toBeVisible()
    await expect(bubble.locator('span.animate-pulse')).toHaveCount(0)
  })

  test('a queued prompt never cuts the running turn\'s speech @fast', async ({ page, bus }) => {
    const one = `alpha ${marker()}`
    const two = `beta ${marker()}`
    await send(page, `!sleep 3 ${one}`)
    await send(page, two)
    // The second prompt waits in the server queue behind the running turn.
    const queued = await bus.next('turn_queued')
    expect(queued.text).toBe(two)
    await expect(page.getByTitle(/^Queued — sent when the running turn/)).toHaveCount(1)
    // The running turn's reply lands and starts playing…
    await expect.poll(() => queuedText(page), { timeout: 10_000 }).toContain(one)
    await page.evaluate(() => window.__speech.start())
    await expect.poll(async () =>
      (await speechRecords(page)).filter((r) => r.event === 'start' && r.text === one).length
    ).toBe(1)
    // …while it is still being read, the queued turn's reply must line
    // up behind it — queueing is not an interruption: nothing is canceled.
    await expect.poll(() => queuedText(page), { timeout: 10_000 }).toBe(`${one} ${two}`)
    expect((await speechRecords(page)).filter((r) => r.event === 'cancel')).toHaveLength(0)
    await page.evaluate(() => window.__speech.finish())
    await page.evaluate(() => window.__speech.start())
    await expect.poll(async () =>
      (await speechRecords(page)).filter((r) => r.event === 'start' && r.text === two).length
    ).toBe(1)
    await page.evaluate(() => window.__speech.finish())
    await expect(page.getByTitle('Stop speaking', { exact: true })).toHaveCount(0)
  })

  test('a user turn still barges in over in-flight automation speech', async ({ page, bus }) => {
    const notice = 'Notice speech in flight.'
    const reply = 'User turn reply.'
    await injected(page, bus, [notice], false, undefined, 'automation')
    await page.evaluate(() => window.__speech.start())
    await expect.poll(async () => (await speechRecords(page)).filter((r) => r.event === 'start').length).toBe(1)
    await injected(page, bus, [reply])
    // The user turn cancels the notice utterance and takes over.
    expect((await speechRecords(page)).filter((r) => r.event === 'cancel')).toHaveLength(1)
    await expect.poll(async () => (await speechRecords(page)).filter((r) => r.event === 'error').length).toBe(1)
    await page.evaluate(() => window.__speech.start())
    await expect.poll(async () => (await speechRecords(page)).filter((r) => r.event === 'start').length).toBe(2)
    await expect(agentBubble(page, reply).getByTitle('Stop speaking', { exact: true })).toHaveCount(1)
    await page.evaluate(() => window.__speech.finish())
    await expect(page.getByTitle('Stop speaking', { exact: true })).toHaveCount(0)
  })
})

test.describe('reply language voices', () => {
  test.beforeEach(async ({ page, speech }) => {
    void speech
    await api.newConversation(`SpeechLang ${marker()}`)
    await page.addInitScript(() => {
      if (!localStorage.getItem('blueclient.settings')) {
        localStorage.setItem('blueclient.settings', JSON.stringify({ autoSpeak: true, voiceMode: false, handsFree: false, speakLastOnly: false }))
      }
      const fake = (name: string, lang: string, localService: boolean) =>
        ({ name, lang, voiceURI: `fake:${name}`, default: false, localService }) as SpeechSynthesisVoice
      const synth = window.speechSynthesis
      const real = synth.getVoices.bind(synth)
      synth.getVoices = () => [
        ...real(),
        fake('es network', 'es-ES', false),
        fake('es local', 'es-ES', true),
        fake('es local 2', 'es-ES', true),
        fake('en local', 'en-US', true),
        fake('pt network', 'pt-PT', false),
      ]
    })
    await navigateReady(page)
    await expect(sendButton(page)).toBeVisible()
  })

  /** A reply assigned to us carrying a detected `lang`. */
  async function replyWithLang(page: Page, bus: Bus, text: string, lang: string, chunked = false) {
    const id = marker()
    bus.emit('speech_assign', { turn_id: id, target: speechClientId(page), source: 'e2e-speech', source_kind: 'user' })
    if (chunked) {
      const first = text.indexOf('. ') + 2
      for (const delta of [text.slice(0, first), text.slice(first)]) {
        bus.emit('agent_chunk', { turn_id: id, source: 'e2e-speech', text: delta })
      }
    }
    agentMessage(bus, { turn_id: id, text, lang })
    bus.emit('turn_end', { turn_id: id })
    await barrier(page, bus)
  }

  /** Persist a settings patch and reload so the store re-reads it. */
  async function setSettings(page: Page, patch: Record<string, unknown>) {
    await page.evaluate((p) => {
      const saved = JSON.parse(localStorage.getItem('blueclient.settings')!)
      localStorage.setItem('blueclient.settings', JSON.stringify({ ...saved, ...p }))
    }, patch)
    await navigateReady(page, true)
  }

  test('a mapped voice reads its language @fast', async ({ page, bus }) => {
    await setSettings(page, { voiceMap: { es: 'fake:es network' } })
    const text = `mapped reply ${marker()}`
    await replyWithLang(page, bus, text, 'es')
    const enqueues = (await speechRecords(page)).filter((r) => r.event === 'enqueue')
    expect(enqueues).toHaveLength(1)
    expect(enqueues[0]!.voice).toBe('fake:es network')
    expect(enqueues[0]!.lang).toBe('es-ES')
  })

  test('an unmapped language auto-picks the first offline voice @fast', async ({ page, bus }) => {
    const text = `auto reply ${marker()}`
    await replyWithLang(page, bus, text, 'es')
    const enqueues = (await speechRecords(page)).filter((r) => r.event === 'enqueue')
    expect(enqueues).toHaveLength(1)
    expect(enqueues[0]!.voice).toBe('fake:es local')
    // A language with only a network voice still matches one.
    await replyWithLang(page, bus, `pt reply ${marker()}`, 'pt')
    const second = (await speechRecords(page)).filter((r) => r.event === 'enqueue')
    expect(second[1]!.voice).toBe('fake:pt network')
  })

  test('chunks queued before the boundary restamp when its lang lands @fast', async ({ page, bus }) => {
    const text = `First sentence of ${marker()}. And the tail of it.`
    await replyWithLang(page, bus, text, 'es', true)
    const enqueues = (await speechRecords(page)).filter((r) => r.event === 'enqueue')
    // The first chunk queued before the message's lang was known…
    expect(enqueues.length).toBeGreaterThanOrEqual(2)
    expect(enqueues[0]!.voice).toBeNull()
    // …the boundary restamped it before the engine picked it up.
    await page.evaluate(() => window.__speech.start())
    await expect.poll(async () =>
      (await speechRecords(page)).filter((r) => r.event === 'start').length
    ).toBe(1)
    const starts = (await speechRecords(page)).filter((r) => r.event === 'start')
    expect(starts[0]!.voice).toBe('fake:es local')
    expect(starts[0]!.lang).toBe('es-ES')
  })

  test('a legacy voiceURI migrates under its language @fast', async ({ page }) => {
    await setSettings(page, { voiceURI: 'fake:es local' })
    await expect.poll(async () =>
      page.evaluate(() => {
        const saved = JSON.parse(localStorage.getItem('blueclient.settings')!)
        return [saved.voiceURI, saved.voiceMap?.es]
      })
    ).toEqual([null, 'fake:es local'])
  })
})
