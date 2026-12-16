import { test, expect } from '../fixtures'
import { openApp, bubbles } from '../helpers'

/** Diagnostic: does the merge-offer bubble render in the live env's
 * current conversation? Waits for history to load, then prints what
 * the chat actually holds. */
test('merge offer diagnostic @fast', async ({ page, liveAuth }) => {
  void liveAuth // fixture activation — seeds the session
  page.on('console', (msg) => {
    const t = msg.text()
    if (t.includes('merge-dbg') || msg.type() === 'error') console.log('CONSOLE:', t)
  })
  page.on('pageerror', (err) => console.log('PAGEERROR:', String(err)))
  await openApp(page)
  const chip = page.locator('button[title^="Conversation - "]').first()
  console.log('CHIP:', await chip.getAttribute('title'))
  // History loads async — give it time, then look.
  await page.waitForTimeout(3000)
  const n = await page.getByTestId('merge-offer-bubble').count()
  console.log('BUBBLES:', n)
  const texts = await bubbles(page).allTextContents()
  console.log('N BUBBLES-TEXT:', texts.length)
  console.log('LAST MSGS:', JSON.stringify(texts.slice(-8), null, 1))
  expect(true).toBeTruthy()
})
