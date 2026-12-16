import { test, expect } from '../fixtures'
import { agentDot, busDot, openApp, voiceDot } from '../helpers'

test.describe('boot @fast', () => {
  test('app loads and connects to the bus', async ({ page }) => {
    const errors: string[] = []
    page.on('pageerror', (e) => errors.push(String(e)))
    await openApp(page)
    await expect(agentDot(page)).toHaveAttribute('title', /— up$/)
    // No voice satellite in the test stack — the dot reports off.
    await expect(voiceDot(page)).toHaveAttribute('title', /— off/)
    await expect(busDot(page)).toHaveAttribute('title', /connected/)
    expect(errors).toEqual([])
  })
})
