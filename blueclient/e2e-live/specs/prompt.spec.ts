import { test, expect } from '../fixtures'
import { bubbles, openApp, send } from '../helpers'

test.describe('prompt @fast', () => {
  // The backend is real — a first token can take a while.
  test.setTimeout(90_000)

  test('a text prompt draws a streaming secretary reply', async ({
    page,
    liveAuth,
  }) => {
    await openApp(page)
    const before = await bubbles(page).count()
    await send(
      page,
      `live-e2e smoke ${Date.now()} — answer with any short reply`
    )
    // Own bubble lands immediately (+1); the secretary's streaming
    // reply adds one more. Loose on purpose: role/bubble presence,
    // never content — the env's real backend answers.
    await expect
      .poll(async () => bubbles(page).count(), { timeout: 60_000 })
      .toBeGreaterThan(before + 1)
    expect(liveAuth.user).toBeTruthy()
  })
})
