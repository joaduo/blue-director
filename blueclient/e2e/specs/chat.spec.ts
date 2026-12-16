import { test, expect } from '../fixtures'
import {
  bubbles,
  openApp,
  send,
  sendButton,
} from '../helpers'

const stamp = () => `e2e-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`

test.describe('chat @fast', () => {
  test('text prompt gets an echo reply', async ({ page }) => {
    await openApp(page)
    const text = `hola ${stamp()}`
    await send(page, text)
    // Own user bubble + the echoed agent bubble — same text, twice.
    await expect(page.getByText(text, { exact: true })).toHaveCount(2)
    // turn_end landed: the interrupt button swaps back to Send.
    await expect(sendButton(page)).toBeVisible()
  })

  test('sequential sends keep their order', async ({ page }) => {
    await openApp(page)
    const t1 = `first ${stamp()}`
    const t2 = `second ${stamp()}`
    await send(page, t1)
    await expect(page.getByText(t1, { exact: true })).toHaveCount(2)
    await send(page, t2)
    await expect(page.getByText(t2, { exact: true })).toHaveCount(2)
    const texts = await bubbles(page).allTextContents()
    const i1 = texts.findIndex((t) => t.includes(t1))
    const i2 = texts.findIndex((t) => t.includes(t2))
    expect(i1).toBeGreaterThanOrEqual(0)
    expect(i2).toBeGreaterThan(i1)
  })
})
