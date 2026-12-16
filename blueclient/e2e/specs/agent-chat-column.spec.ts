/** The agent chat opens as a drawer column beside the secretary stage
 * instead of replacing it: the slim header bar expands into the full
 * controls, and the header buttons move the chat between column and
 * stage modes (`settings.agentChatStage` persists the pick). Sessions
 * are faked over REST — the e2e stack runs no blue-agent sidecar. */
import type { Page } from '@playwright/test'
import { test, expect } from '../fixtures'
import { openApp } from '../helpers'

const BLUE_ID = 'devin-column-0001'

function session() {
  return {
    dispatch_id: 'disp-c1',
    blue_id: BLUE_ID,
    agent: 'devin',
    project: 'proj',
    name: 'column-work',
    title: null,
    plan_path: null,
    state: 'idle',
    pending_permission: false,
    usage: null,
    last_activity: 1794900000,
    done: true,
    created_at: 1794900000,
    model: 'opus',
    notify: true,
  }
}

async function routeAgentChat(page: Page, s = session()) {
  await page.route(
    (url) => url.pathname === '/agent/agents/sessions',
    (route) => route.fulfill({ json: { sessions: [s] } })
  )
  await page.route(
    (url) => url.pathname === `/agent/agents/sessions/${BLUE_ID}`,
    (route) => route.fulfill({ json: s })
  )
  await page.route(
    (url) =>
      url.pathname === `/agent/agents/sessions/${BLUE_ID}/events`,
    (route) => route.fulfill({ json: { events: [] } })
  )
}

const chatView = (page: Page) => page.getByTestId('agent-chat-view')

test('agent chat docks beside the secretary stage @fast', async ({
  page,
}) => {
  await page.setViewportSize({ width: 1280, height: 800 })
  // A resized column width persists in settings — the stage-mode bug
  // kept that inline width, so seed a narrow one to catch it.
  await page.addInitScript(() => {
    localStorage.setItem(
      'blueclient.settings',
      JSON.stringify({ drawerWidths: { agentChat: 400 } })
    )
  })
  await routeAgentChat(page)
  await openApp(page)
  await page.getByTitle(/^Agents —/).first().click()
  await page
    .locator('aside li', { hasText: 'column-work' })
    .getByTitle(/^Open agent chat/)
    .click()

  // The chat is a column — the agents drawer and the secretary stage
  // (its composer) stay visible beside it.
  const view = chatView(page)
  await expect(view).toBeVisible()
  await expect(view).toHaveAttribute('data-mode', 'drawer')
  await expect(
    page.getByPlaceholder(/Message the secretary/)
  ).toBeVisible()
  await expect(page.locator('aside')).toHaveCount(1)
  const dockedW = (await view.boundingBox())!.width
  expect(dockedW).toBeCloseTo(400, 0)

  // Collapsed slim bar first — the header controls hide one click deep.
  const bell = view.getByTitle(/^Mute secretary notifications/)
  await expect(bell).toBeHidden()
  await view.getByTestId('agent-chat-headerbar').click()
  await expect(bell).toBeVisible()
  await view.getByTestId('agent-chat-headerbar').click()
  await expect(bell).toBeHidden()

  // Expand to stage — the chat replaces the secretary stage and takes
  // its full width (the persisted column width must not leak in).
  await view.getByTitle(/^Expand to stage/).click()
  await expect(view).toHaveAttribute('data-mode', 'stage')
  await expect(
    page.getByPlaceholder(/Message the secretary/)
  ).toBeHidden()
  const stageW = (await view.boundingBox())!.width
  const mainW = (await page.locator('main').boundingBox())!.width
  expect(stageW).toBeGreaterThan(dockedW)
  expect(Math.abs(stageW - mainW)).toBeLessThanOrEqual(1)

  // Dock back — the column returns beside the secretary stage at its
  // persisted width.
  await view.getByTitle(/^Dock as column/).click()
  await expect(view).toHaveAttribute('data-mode', 'drawer')
  await expect(
    page.getByPlaceholder(/Message the secretary/)
  ).toBeVisible()
  expect((await view.boundingBox())!.width).toBeCloseTo(dockedW, 0)
})

test('Escape hides the column after open drawers @fast', async ({
  page,
}) => {
  await page.setViewportSize({ width: 1280, height: 800 })
  await routeAgentChat(page)
  await openApp(page)
  await page.getByTitle(/^Agents —/).first().click()
  await page
    .locator('aside li', { hasText: 'column-work' })
    .getByTitle(/^Open agent chat/)
    .click()
  const view = chatView(page)
  await expect(view).toBeVisible()

  // Esc closes columns right-to-left: the agents drawer first, then
  // the chat column — the chat stays tracked in the rail.
  await page.keyboard.press('Escape')
  await expect(page.locator('aside')).toHaveCount(0)
  await expect(view).toBeVisible()
  await page.keyboard.press('Escape')
  await expect(view).toBeHidden()
  await expect(
    page.getByTitle(/^Agent chat — column-work/)
  ).toBeVisible()
})

test('the column overlays the stage on mobile @fast', async ({
  page,
}) => {
  await page.setViewportSize({ width: 500, height: 800 })
  await routeAgentChat(page)
  await openApp(page)
  await page.getByTitle(/^Agents —/).first().click()
  await page
    .locator('aside li', { hasText: 'column-work' })
    .getByTitle(/^Open agent chat/)
    .click()

  // Selecting the chat collapsed the drawer (mobile) and the column
  // overlays the stage with a tap-to-hide scrim — like the drawers.
  const view = chatView(page)
  await expect(view).toBeVisible()
  await expect(page.locator('aside')).toHaveCount(0)
  await expect(view).toHaveCSS('position', 'absolute')
  const scrim = page.getByTestId('drawer-scrim')
  await expect(scrim).toBeVisible()
  // The w-80 column covers the scrim's center — tap the exposed strip.
  await scrim.click({ position: { x: 400, y: 400 } })
  await expect(view).toBeHidden()
})
