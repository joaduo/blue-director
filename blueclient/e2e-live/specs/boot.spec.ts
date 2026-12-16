import { test, expect } from '../fixtures'
import { agentDot, authModal, busDot, composer, openApp } from '../helpers'

test.describe('boot @fast', () => {
  test('app boots authenticated on the live env', async ({
    page,
    liveAuth,
  }) => {
    const errors: string[] = []
    page.on('pageerror', (e) => errors.push(String(e)))
    await openApp(page)
    // A returning session: the login modal never shows and the real
    // stack answers — agent up, bus connected, composer usable.
    await expect(authModal(page)).toHaveCount(0)
    await expect(agentDot(page)).toHaveAttribute('title', /— up$/)
    await expect(busDot(page)).toHaveAttribute('title', /connected/)
    await expect(composer(page)).toBeVisible()
    expect(errors).toEqual([])
    expect(liveAuth.user).toBeTruthy()
  })
})
