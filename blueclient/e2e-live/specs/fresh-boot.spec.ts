/** Fresh-boot spec — pairs with `scripts/e2e/e2e-env-reset.sh <env>` (fresh
 * profile): an empty secretary home must boot to a sane first-run
 * state — authenticated session, real stack up, drawers render.
 * Tagged @reset (not @fast): it is only meaningful right after a
 * reset, never against an env with accumulated state. */
import { test, expect } from '../fixtures'
import { agentDot, authModal, busDot, composer, openApp } from '../helpers'

test.describe('fresh boot @reset', () => {
  test('an empty home boots to a sane first-run state', async ({
    page,
    liveAuth,
  }) => {
    const errors: string[] = []
    page.on('pageerror', (e) => errors.push(String(e)))
    await openApp(page)

    await expect(authModal(page)).toHaveCount(0)
    await expect(agentDot(page)).toHaveAttribute('title', /— up$/)
    await expect(busDot(page)).toHaveAttribute('title', /connected/)
    await expect(composer(page)).toBeVisible()

    // Empty state is fine — the assertion is that the drawers render,
    // not what they hold (the current conversation auto-creates).
    for (const tip of [
      /^Plan drafts/,
      /^Agents —/,
      /^Secretary — conversations/,
    ]) {
      await page.getByTitle(tip).first().click()
      await expect(page.locator('aside').first()).toBeVisible()
      await expect(composer(page)).toBeVisible()
    }

    expect(errors).toEqual([])
    expect(liveAuth.user).toBeTruthy()
  })
})
