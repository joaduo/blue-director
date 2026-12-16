import { test, expect } from '../fixtures'
import { busDot, openApp, send } from '../helpers'

const stamp = () => `e2e-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`

test.describe('history', () => {
  test('sent messages survive a page reload', async ({ page }) => {
    await openApp(page)
    const text = `persist ${stamp()}`
    await send(page, text)
    await expect(page.getByText(text, { exact: true })).toHaveCount(2)

    await page.reload()
    await expect(busDot(page)).toHaveAttribute('title', /connected/)
    // The REST page renders the stored conversation — user bubble +
    // the recorded echo.
    await expect(page.getByText(text, { exact: true })).toHaveCount(2)
  })
})
