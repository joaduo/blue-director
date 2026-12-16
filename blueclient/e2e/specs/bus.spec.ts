import { test, expect } from '../fixtures'
import { busDot, interruptButton, openApp, sendButton } from '../helpers'

test.describe('bus injection', () => {
  test('injected turn streams chunks then finalizes', async ({
    page,
    bus,
  }) => {
    await openApp(page)
    const turnId = `e2e-inj-${Date.now()}`
    const finalText = `injected reply ${turnId}`

    bus.emit('user_message', {
      turn_id: turnId,
      source: 'e2e-bot',
      text: 'injected ping',
    })
    bus.journal(turnId, 'user_message', { text: 'injected ping' })
    bus.emit('agent_chunk', {
      turn_id: turnId,
      source: 'e2e-bot',
      text: 'injected ',
    })
    // The streaming bubble opens mid-turn…
    await expect(page.getByText('injected ping')).toBeVisible()
    bus.emit('agent_chunk', {
      turn_id: turnId,
      source: 'e2e-bot',
      text: 'reply',
    })
    // …then agent_message + turn_end close it with the final text.
    bus.emit('agent_message', {
      turn_id: turnId,
      source: 'e2e-bot',
      text: finalText,
      interrupted: false,
    })
    bus.journal(turnId, 'message', { text: finalText })
    bus.emit('turn_end', { turn_id: turnId, interrupted: false })
    await expect(
      page.getByText(finalText, { exact: true })
    ).toBeVisible()
    // Foreign user bubble shows its declared source label.
    await expect(page.getByText('e2e-bot')).toBeVisible()
  })

  test('voice peer can prompt on behalf of a client', async ({
    page,
    bus,
  }) => {
    await openApp(page)
    const text = `forwarded take ${Date.now()}`
    // Real turn through the echo backend: honored because the bus
    // fixture hello'd as client "voice". The turn is the phone's.
    bus.prompt(text, `e2e-fwd-${Date.now()}`, 'blue-smart-e2e')
    // User bubbles render right-aligned; the agent echo doesn't
    // carry the declared source label.
    const userBubble = page.locator('div.flex.justify-end', {
      hasText: text,
    })
    await expect(userBubble).toContainText('blue-smart-e2e')
    // The echo reply lands too (turn runs on the bus, not the socket).
    await expect(page.getByText(text, { exact: true })).toHaveCount(2)
  })

  test('events stored during a drop appear once after reconnecting', async ({
    page,
    bus,
  }) => {
    await openApp(page)
    const turnId = `e2e-drop-${Date.now()}`
    const reply = `missed while offline ${turnId}`
    await page.evaluate(() =>
      (window as unknown as { __busDrop: () => void }).__busDrop()
    )
    await expect(busDot(page)).toHaveAttribute('title', /disconnected/)
    bus.emit('user_message', { turn_id: turnId, source: 'e2e-bot', text: `asked ${turnId}` })
    bus.emit('agent_message', { turn_id: turnId, source: 'e2e-bot', text: reply })
    bus.journal(turnId, 'user_message', { text: `asked ${turnId}` })
    bus.journal(turnId, 'message', { text: reply })
    bus.emit('turn_end', { turn_id: turnId, interrupted: false })
    // Reconnect → hello_ack → REST catch-up after the last seen id.
    await expect(busDot(page)).toHaveAttribute('title', /— connected/)
    await expect(page.getByText(reply, { exact: true })).toHaveCount(1)
    await expect(page.getByText(`asked ${turnId}`, { exact: true })).toHaveCount(1)
  })

  test('interrupt click sends an interrupt frame', async ({
    page,
    bus,
  }) => {
    const sent: string[] = []
    page.on('websocket', (ws) =>
      ws.on('framesent', (f) => sent.push(String(f.payload)))
    )
    await openApp(page)
    // A foreign turn opens → externalThinking → interrupt shows.
    bus.emit('user_message', {
      turn_id: `e2e-int-${Date.now()}`,
      source: 'e2e-bot',
      text: 'thinking…',
    })
    await expect(interruptButton(page)).toBeVisible()
    await interruptButton(page).click()
    await expect
      .poll(() => sent.some((f) => f.includes('"interrupt"')))
      .toBe(true)
    // The button stays while the (fake) turn remains open — the
    // secretary ignores interrupts on the echo backend.
    await expect(sendButton(page)).not.toBeVisible()
  })
})
