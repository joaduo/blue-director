/** Plan-row toggle semantics: re-clicking an open row closes the
 * plan detail, and re-clicking a row's console button while its chat
 * is the active view hides it (the chat stays tracked in the rail).
 * The agent chat's top-left back arrow — same spot as the plan
 * detail's — returns to the secretary stage in both column and stage
 * modes. Plans and agent sessions are faked over REST. */
import type { Page } from '@playwright/test'
import { test, expect } from '../fixtures'
import { openApp } from '../helpers'

const BLUE_ID = 'devin-toggle-01'

const PLAN = {
  path: 'docs/plans/conv-1/foo-plan.md',
  name: 'conv-1/foo-plan.md',
  modified: '2026-01-01T00:00:00',
  dispatch: {
    id: 'disp-1',
    done: false,
    state: 'running',
    agent: 'devin',
    blue_id: BLUE_ID,
  },
}

function session() {
  return {
    dispatch_id: 'disp-1',
    blue_id: BLUE_ID,
    agent: 'devin',
    project: 'proj',
    name: 'foo-plan',
    title: null,
    plan_path: PLAN.path,
    state: 'running',
    pending_permission: false,
    usage: null,
    last_activity: 1794900000,
    done: false,
    created_at: 1794900000,
    model: 'opus',
    notify: true,
  }
}

async function seed(page: Page) {
  await page.route(
    (url) => url.pathname.startsWith('/agent/plans'),
    (route) => {
      const url = new URL(route.request().url())
      if (url.pathname === '/agent/plans')
        return route.fulfill({
          json: {
            groups: [
              {
                key: 'conv-1',
                label: 'conv',
                ref: 'r1',
                current: true,
                plans: [PLAN],
              },
            ],
          },
        })
      if (url.pathname === `/agent/plans/${PLAN.name}`)
        return route.fulfill({
          json: { name: PLAN.name, content: '# Foo plan\n' },
        })
      return route.fallback()
    }
  )
  await page.route(
    (url) => url.pathname === '/agent/agents/sessions',
    (route) => route.fulfill({ json: { sessions: [session()] } })
  )
  await page.route(
    (url) => url.pathname === `/agent/agents/sessions/${BLUE_ID}`,
    (route) => route.fulfill({ json: session() })
  )
  await page.route(
    (url) => url.pathname === `/agent/agents/sessions/${BLUE_ID}/events`,
    (route) => route.fulfill({ json: { events: [] } })
  )
}

test('plan row toggles detail and agent chat; back arrow returns @fast', async ({
  page,
}) => {
  await page.setViewportSize({ width: 1280, height: 800 })
  await seed(page)
  await openApp(page)

  const drawerBtn = page.getByTitle(/^Plan drafts — preview and dispatch/)
  await drawerBtn.click()
  const drawer = page.locator('aside').first()
  const row = drawer.locator('li', { hasText: 'foo-plan.md' })

  // Clicking the open row again closes the detail column.
  await row.click()
  await expect(page.getByTestId('plan-detail-name')).toBeVisible()
  await row.click()
  await expect(page.getByTestId('plan-detail-name')).toBeHidden()
  await row.click()
  await expect(page.getByTestId('plan-detail-name')).toBeVisible()

  // The console button opens the chat as a column stacked beside the
  // drawer — the plans drawer stays open, it isn't replaced.
  await row.getByTitle(/^Open agent chat/).click()
  const view = page.getByTestId('agent-chat-view')
  await expect(view).toBeVisible()
  await expect(view).toHaveAttribute('data-mode', 'drawer')
  await expect(drawer).toBeVisible()

  // The active chat turns the row's button into a hide toggle — the
  // drawer stays open so the row can reopen it.
  const hideBtn = row.getByTitle(/^Hide agent chat/)
  await expect(hideBtn).toBeVisible()
  await hideBtn.click()
  await expect(view).toBeHidden()
  await expect(drawer).toBeVisible()
  await expect(page.getByTitle(/^Agent chat — foo plan/)).toBeVisible()

  // Still tracked in the rail: the button switches back to it.
  await row.getByTitle(/^Switch to this agent chat/).click()
  await expect(view).toBeVisible()

  // Column mode: the top-left slim-bar arrow hides the chat.
  await view.getByTitle(/^Hide this column/).click()
  await expect(view).toBeHidden()

  // Stage mode: the same top-left arrow returns to the secretary.
  await page.getByTitle(/^Agent chat — foo plan/).click()
  await expect(view).toBeVisible()
  await view.getByTitle(/^Expand to stage/).click()
  await expect(view).toHaveAttribute('data-mode', 'stage')
  await view.getByTitle(/^Back to secretary \(Esc\)/).click()
  await expect(view).toBeHidden()
  await expect(
    page.getByPlaceholder(/Message the secretary/)
  ).toBeVisible()
  await expect(page.getByTitle(/^Agent chat — foo plan/)).toBeVisible()
})

test('agents drawer: row title and console button toggle the chat @fast', async ({
  page,
}) => {
  await page.setViewportSize({ width: 1280, height: 800 })
  await seed(page)
  await openApp(page)

  await page.getByTitle(/^Agents —/).first().click()
  const drawer = page.locator('aside').first()
  const row = drawer.locator('li', { hasText: 'foo plan' })

  // The row's first line opens the worker console — stacked beside
  // the drawer, which stays open.
  await row.getByTitle(/^Worker console/).click()
  const view = page.getByTestId('agent-chat-view')
  await expect(view).toBeVisible()
  await expect(view).toHaveAttribute('data-mode', 'drawer')
  await expect(drawer).toBeVisible()

  // The console button becomes a hide toggle — second click hides the
  // chat, the drawer is untouched.
  await row.getByTitle(/^Hide agent chat/).click()
  await expect(view).toBeHidden()
  await expect(drawer).toBeVisible()
  await expect(page.getByTitle(/^Agent chat — foo plan/)).toBeVisible()

  // The row title toggles it back (the chat is still in the rail).
  await row.getByTitle(/^Worker console/).click()
  await expect(view).toBeVisible()

  // The plan button on the same row toggles the detail column.
  await row.getByTitle(/^View assigned plan/).click()
  await expect(page.getByTestId('plan-detail-name')).toBeVisible()
  await row.getByTitle(/^Close the plan column/).click()
  await expect(page.getByTestId('plan-detail-name')).toBeHidden()
})

const LANE_KEY = 'proj:main'

const QUEUE_ENTRY = {
  id: 'e-1',
  plan_path: PLAN.path,
  project: 'proj',
  checkout: 'main',
  status: 'dispatched',
  enqueued_at: '2026-01-01T00:00:00',
  agent: 'devin',
  blue_id: BLUE_ID,
  phase: 'running',
}

const PROJECT = {
  name: 'proj',
  path: '/tmp/proj',
  checkouts: [
    {
      name: 'main',
      path: '/tmp/proj',
      worktree: false,
      provisioned: true,
      branch: 'worker/foo-plan',
      head: 'abc1234def',
      dirty: false,
      busy: true,
      sessions: [
        {
          blue_id: BLUE_ID,
          agent: 'devin',
          state: 'running',
          name: 'foo-plan',
          plan_path: PLAN.path,
        },
      ],
      queue: {
        key: LANE_KEY,
        project: 'proj',
        checkout: 'main',
        pending: 0,
        entries: [QUEUE_ENTRY],
      },
      claim: {
        project: 'proj',
        checkout: 'main',
        blue_id: BLUE_ID,
        agent: 'devin',
      },
      actions: { enabled: true },
      probed: true,
    },
  ],
  probed: true,
}

async function seedProjects(page: Page) {
  // The drawer's progressive stream: skeleton shells, the probed
  // project, done — the real server's SSE shape in one body.
  await page.route(
    (url) => url.pathname === '/agent/projects/overview/stream',
    (route) =>
      route.fulfill({
        headers: { 'Content-Type': 'text/event-stream' },
        body:
          `event: skeleton\ndata: ${JSON.stringify({
            projects: [
              {
                name: 'proj',
                path: '/tmp/proj',
                checkouts: [{ name: 'main', path: '/tmp/proj' }],
              },
            ],
          })}\n\n` +
          `event: project\ndata: ${JSON.stringify({ project: PROJECT })}\n\n` +
          'event: done\ndata: {}\n\n',
      })
  )
  await page.route(
    (url) => url.pathname === '/agent/projects/overview',
    (route) => route.fulfill({ json: { projects: [PROJECT] } })
  )
  await page.route(
    (url) =>
      url.pathname ===
      `/agent/plan-queues/${encodeURIComponent(LANE_KEY)}/${QUEUE_ENTRY.id}`,
    (route) =>
      route.fulfill({
        json: {
          key: LANE_KEY,
          entry: QUEUE_ENTRY,
          plan: { path: PLAN.path, content: '# Foo plan\n' },
        },
      })
  )
}

test('projects drawer: plan row and console buttons toggle @fast', async ({
  page,
}) => {
  await page.setViewportSize({ width: 1280, height: 800 })
  await seed(page)
  await seedProjects(page)
  await openApp(page)

  await page.getByTitle(/^Projects —/).click()
  const drawer = page.locator('aside').first()
  const row = drawer.locator('li', { hasText: 'foo plan' })
  await expect(row).toBeVisible()

  // The plan row toggles its detail column.
  const backToTree = page.getByTitle(/^Back to the tree/)
  await row.click()
  await expect(backToTree).toBeVisible()
  await row.click()
  await expect(backToTree).toBeHidden()
  await row.click()
  await expect(backToTree).toBeVisible()

  // The queue entry's console button opens the chat stacked beside
  // the drawer — detail column stays too.
  await row.getByTitle(/open chat$/).click()
  const view = page.getByTestId('agent-chat-view')
  await expect(view).toBeVisible()
  await expect(view).toHaveAttribute('data-mode', 'drawer')
  await expect(drawer).toBeVisible()
  await expect(backToTree).toBeVisible()

  // Second click on the same opener hides the chat — the drawer and
  // the detail column are untouched.
  await row.getByTitle(/^Hide agent chat/).click()
  await expect(view).toBeHidden()
  await expect(drawer).toBeVisible()
  await expect(backToTree).toBeVisible()

  // The checkout's console button shares the toggle: it switches the
  // chat back on, then hides it again. (Both consoles show the same
  // tip — the checkout's sits earlier in the DOM.)
  const checkoutBtn = drawer
    .getByTitle(/^Switch to this agent chat/)
    .first()
  await checkoutBtn.click()
  await expect(view).toBeVisible()
  await drawer.getByTitle(/^Hide agent chat/).first().click()
  await expect(view).toBeHidden()
  await expect(drawer).toBeVisible()
})
