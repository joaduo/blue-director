/** The bookmarks drawer floats (unpinned) by default — an overlay
 * above the docked columns that doesn't push the chat stage — while a
 * header pin toggle docks it as a column like every other drawer. The
 * pin persists in settings; the float state itself is session-only. */
import { test, expect } from '../fixtures'
import type { Page } from '@playwright/test'
import { api, composer, openApp } from '../helpers'

const railBookmarks = (page: Page) =>
  page.getByTitle(/^Bookmarks —/).first()
const railConversations = (page: Page) =>
  page.getByTitle(/^Secretary — conversations/).first()

/** Seed a real bookmark: post a prompt to the current conversation,
 * find its stored `user_message` journal event, POST /bookmarks. */
async function seedBookmark(text: string) {
  const { ref } = await api.get<{ ref: string }>('/session')
  await api.post(`/conversations/${encodeURIComponent(ref)}/prompt`, {
    text,
    source: 'e2e',
  })
  // The prompt's journal event lands when the secretary picks the
  // turn up — poll until it's stored.
  let eventId: number | undefined
  await expect
    .poll(async () => {
      const res = await api.get<{
        events: {
          id: number
          type: string
          frame?: { kind?: string; data?: { text?: string } }
        }[]
      }>(`/conversations/${encodeURIComponent(ref)}/events?limit=30`)
      eventId = res.events.find(
        (e) =>
          e.type === 'journal' &&
          e.frame?.kind === 'user_message' &&
          e.frame.data?.text?.includes(text)
      )?.id
      return eventId
    })
    .not.toBeUndefined()
  await api.post('/bookmarks', { ref, event_id: eventId })
}

test.describe('bookmarks drawer — floating vs pinned', () => {
  test.beforeEach(async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 800 })
    await openApp(page)
  })

  test('floats by default, pins docked, pin persists across reload @fast', async ({
    page,
  }) => {
    const box = composer(page)
    const before = (await box.boundingBox())!

    // Default is floating: the panel opens without pushing the stage.
    await railBookmarks(page).click()
    const drawer = page.locator('aside').first()
    await expect(drawer).toBeVisible()
    expect((await box.boundingBox())!.width).toBe(before.width)

    // Pinning docks it — the stage shrinks like with any drawer.
    await drawer.getByTitle(/^Floating —/).click()
    await expect
      .poll(async () => (await box.boundingBox())!.width)
      .toBeLessThan(before.width)

    // The pin survives a reload — the rail pick opens docked again.
    await openApp(page)
    await railBookmarks(page).click()
    const again = page.locator('aside').first()
    await expect(again).toBeVisible()
    await expect
      .poll(async () => (await composer(page).boundingBox())!.width)
      .toBeLessThan(before.width)
    // Unpinning migrates the open drawer back to the float.
    await again.getByTitle(/^Pinned —/).click()
    await expect
      .poll(async () => (await composer(page).boundingBox())!.width)
      .toBe(before.width)
  })

  test('the floating panel stays up over other drawers; Esc unwinds @fast', async ({
    page,
  }) => {
    await railBookmarks(page).click()
    await expect(page.locator('aside')).toHaveCount(1)

    // A docked drawer opens beneath — the float isn't replaced.
    await railConversations(page).click()
    await expect(page.locator('aside')).toHaveCount(2)

    // Esc closes the docked column first, then the floating panel.
    await page.keyboard.press('Escape')
    await expect(page.locator('aside')).toHaveCount(1)
    await page.keyboard.press('Escape')
    await expect(page.locator('aside')).toHaveCount(0)
  })

  test('a jump hides the floating panel; pinned stays open @fast', async ({
    page,
  }) => {
    await seedBookmark('e2e bm jump target')

    await railBookmarks(page).click()
    const drawer = page.locator('aside').first()
    await expect(drawer).toBeVisible()
    await drawer
      .locator('li', { hasText: 'e2e bm jump target' })
      .click()
    // Floating: the successful jump auto-hid the panel.
    await expect(drawer).toBeHidden()

    // Reopen and pin — the same jump leaves the docked column open.
    await railBookmarks(page).click()
    const docked = page.locator('aside').first()
    await expect(docked).toBeVisible()
    await docked.getByTitle(/^Floating —/).click()
    await docked
      .locator('li', { hasText: 'e2e bm jump target' })
      .click()
    await expect(docked).toBeVisible()
  })

  test('mobile keeps the scrim overlay and hides the pin @fast', async ({
    page,
  }) => {
    await page.setViewportSize({ width: 500, height: 800 })
    await railBookmarks(page).click()
    const drawer = page.locator('aside').first()
    await expect(drawer).toBeVisible()
    // Below sm the pin is gone — every drawer overlays with a scrim.
    await expect(drawer.getByTitle(/^Floating —/)).toBeHidden()
    await expect(page.getByTestId('drawer-scrim')).toBeVisible()
  })
})
