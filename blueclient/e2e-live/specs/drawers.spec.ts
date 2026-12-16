import { test, expect } from '../fixtures'
import { composer, openApp } from '../helpers'

test.describe('drawers @fast', () => {
  test.beforeEach(async ({ liveAuth, page }) => {
    void liveAuth // fixture activation — seeds the session
    await openApp(page)
  })

  for (const [name, tip] of [
    ['plans', /^Plan drafts/],
    ['agents', /^Agents —/],
  ] as const) {
    test(`${name} drawer renders`, async ({ page }) => {
      await page.getByTitle(tip).first().click()
      // Empty states are fine — the assertion is that the live
      // drawer renders beside the chat, not what it contains.
      await expect(page.locator('aside').first()).toBeVisible()
      await expect(composer(page)).toBeVisible()
    })
  }
})
