import { test as base } from '@playwright/test'
import { authProblem, loadAuth, type E2eAuth } from './auth'

export { expect } from '@playwright/test'

/** `liveAuth` — seeds the env's e2e client credential into
 * localStorage before any app script runs: the app boots as a
 * returning session, exactly like a real browser after first login.
 * Specs that exercise the modal itself skip this fixture and drive
 * `loadAuth()` directly. */
export const test = base.extend<{ liveAuth: E2eAuth }>({
  liveAuth: async ({ page }, use) => {
    const auth = loadAuth()
    const problem = authProblem(auth)
    base.skip(problem !== null, problem ?? '')
    await page.addInitScript((a) => {
      localStorage.setItem(
        'blueclient.auth',
        JSON.stringify({ user: a.user, h1: a.h1 })
      )
    }, auth as E2eAuth)
    await use(auth as E2eAuth)
  },
})
