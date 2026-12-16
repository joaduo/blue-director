import { test, expect } from '../fixtures'
import { openApp } from '../helpers'

test.describe('conversations drawer @fast', () => {
  test('lists the live conversations', async ({ page, liveAuth }) => {
    await openApp(page)
    await page
      .getByTitle(/^Secretary — conversations/)
      .first()
      .click()
    const drawer = page.locator('aside').first()
    await expect(drawer).toBeVisible()
    // A booted env always holds at least its current conversation —
    // `li.group` rows, same shape the owned suite uses.
    await expect(drawer.locator('li.group').first()).toBeVisible()
    expect(liveAuth.user).toBeTruthy()
  })
})
