/** The one spec that consumes the plaintext `password` — it drives
 * the real login modal instead of seeding H1. Skipped when the auth
 * file carries no password (H1-only installs still run the rest of
 * the suite). */
import { test, expect } from '../fixtures'
import { loadAuth } from '../auth'
import { authModal, composer } from '../helpers'
import { AUTH_FILE } from '../stack'

const auth = loadAuth()

test.describe('login modal @fast', () => {
  test.skip(
    !auth?.password,
    `${AUTH_FILE} has no "password" — add it to type the modal flow`
  )

  test('modal login boots the app', async ({ page }) => {
    // No liveAuth fixture: storage starts empty, the env's auth gate
    // rejects the boot and the forced-login modal appears.
    await page.goto('/')
    await expect(authModal(page)).toBeVisible({ timeout: 15_000 })

    await page.locator('form input[autocomplete="username"]').fill(auth!.user)
    await page.locator('form input[type="password"]').fill(auth!.password!)
    await page.getByRole('button', { name: 'Connect', exact: true }).click()

    // saveCredentials reloads the page; it comes back authenticated.
    await expect(authModal(page)).toHaveCount(0)
    await expect(composer(page)).toBeVisible({ timeout: 15_000 })
  })
})
