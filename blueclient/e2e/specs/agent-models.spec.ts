/** Model selection for coding-agent sessions: the plan preview's
 * dispatch model picker (scoped to the picked backend), the agent
 * chat header's live model switch and the session list's model
 * micro-label. `/agents/models`, `/agents/sessions*` and `/dispatch`
 * are faked per test — the e2e stack runs no blue-agent sidecar. */
import type { Page, Route } from '@playwright/test'
import { test, expect } from '../fixtures'
import { openApp } from '../helpers'

const BLUE_ID = 'claude-alpha-0001'
const PLAN = 'docs/plans/conv-1/foo-plan.md'

const MODELS = {
  devin: {
    models: [
      { value: 'swe-1', name: 'SWE 1' },
      { value: 'swe-2', name: 'SWE 2' },
    ],
    default: 'swe-1',
    live_switch: true,
  },
  claude: {
    models: [
      { value: 'opus', name: 'Opus' },
      { value: 'sonnet', name: 'Sonnet' },
    ],
    default: 'sonnet',
    live_switch: false,
  },
}

function session(model: string | null) {
  return {
    dispatch_id: 'disp0001',
    blue_id: BLUE_ID,
    agent: 'claude',
    project: 'proj',
    name: 'alpha-work',
    title: null,
    plan_path: '/checkout/.plans/foo-plan.md',
    state: 'idle',
    pending_permission: false,
    usage: null,
    last_activity: 1794900000,
    done: true,
    created_at: 1794900000,
    model,
  }
}

/** Fake catalog + one session + its plan draft. */
async function seed(page: Page, current: { model: string | null }) {
  await page.route(
    (url) => url.pathname === '/agent/agents/models',
    (route) => route.fulfill({ json: { models: MODELS } })
  )
  await page.route(
    (url) => url.pathname === '/agent/agents/backends',
    (route) =>
      route.fulfill({ json: { enabled: ['devin', 'claude'], default: 'devin' } })
  )
  await page.route(
    (url) => url.pathname === '/agent/projects',
    (route) =>
      route.fulfill({ json: { projects: [{ name: 'proj', path: '/p' }] } })
  )
  await page.route(
    (url) => url.pathname === '/agent/agents/sessions',
    (route) =>
      route.fulfill({ json: { sessions: [session(current.model)] } })
  )
  await page.route(
    (url) => url.pathname.startsWith(`/agent/agents/sessions/${BLUE_ID}`),
    (route) => {
      const path = new URL(route.request().url()).pathname
      if (path.endsWith('/events')) {
        return route.fulfill({ json: { events: [] } })
      }
      if (path.endsWith('/notify')) return route.fulfill({ json: {} })
      if (path === `/agent/agents/sessions/${BLUE_ID}`) {
        return route.fulfill({ json: session(current.model) })
      }
      return route.fallback()
    }
  )
  await page.route(
    (url) => url.pathname === '/agent/plans',
    (route) =>
      route.fulfill({
        json: {
          groups: [
            {
              key: 'conv-1',
              label: 'conv',
              ref: 'r1',
              current: true,
              plans: [
                {
                  path: PLAN,
                  name: 'conv-1/foo-plan.md',
                  modified: '2026-01-01T00:00:00',
                  dispatch: null,
                },
              ],
            },
          ],
        },
      })
  )
  await page.route(
    (url) => url.pathname === '/agent/plans/conv-1/foo-plan.md',
    (route) =>
      route.fulfill({
        json: { name: 'conv-1/foo-plan.md', content: '# Plan\nDo things.' },
      })
  )
}

async function openPlanColumn(page: Page, drawerOpen = false) {
  if (!drawerOpen) await page.getByTitle(/^Agents —/).first().click()
  const row = page.locator('aside').first().locator('li', { hasText: 'foo plan' })
  await row.getByTitle(/^View assigned plan/).click()
  return page.locator('aside').nth(1)
}

test('dispatch model picker follows the backend and sends model @fast', async ({
  page,
}) => {
  await seed(page, { model: 'opus' })
  const bodies: Record<string, unknown>[] = []
  await page.route(
    (url) => url.pathname === '/agent/dispatch',
    (route: Route) => {
      bodies.push(route.request().postDataJSON())
      return route.fulfill({ json: { dispatch_id: 'd2', blue_id: 'b2' } })
    }
  )
  await openApp(page)
  const col = await openPlanColumn(page)
  const backend = col.getByTitle(/^Coding-agent backend/)
  const model = col.getByTitle(/^Model - /)

  // Closed controls are icon-first: the backend pill is icon + name
  // without the default marker; the brain trigger carries no text.
  await expect(backend.locator('svg')).toBeVisible()
  await expect(backend).toContainText('devin')
  await expect(backend).not.toContainText('default')
  await expect(model).toHaveText('')

  // Server default backend (devin) → its catalog, default first.
  await model.click()
  const modelMenu = col.getByTestId('model-menu')
  await expect(modelMenu.getByRole('button')).toHaveText([
    'Default (SWE 1)',
    'SWE 1',
    'SWE 2',
  ])
  await modelMenu.getByRole('button', { name: 'SWE 2' }).click()
  // Changing the backend swaps the list and resets to its default.
  await backend.click()
  await col
    .getByTestId('backend-menu')
    .getByRole('button', { name: 'claude' })
    .click()
  await model.click()
  await expect(modelMenu.getByRole('button')).toHaveText([
    'Default (Sonnet)',
    'Opus',
    'Sonnet',
  ])
  // The backend default stays checked after the switch.
  await expect(
    modelMenu.getByRole('button', { name: 'Default (Sonnet)' }).locator('svg')
  ).not.toHaveClass(/invisible/)
  await modelMenu.getByRole('button', { name: 'Opus' }).click()

  const go = col.getByTitle(/^Dispatch to the coding agent/)
  await go.click()
  await col.getByTitle(/^Confirm dispatch/).click()
  await expect.poll(() => bodies.length).toBe(1)
  expect(bodies[0]).toMatchObject({
    plan_path: PLAN,
    agent: 'claude',
    model: 'opus',
  })

  // Default sends no model at all — dispatch keeps the column open
  // for its inline result, so toggle it closed and reopen for the
  // pickers to reset.
  await page
    .locator('aside')
    .first()
    .locator('li', { hasText: 'foo plan' })
    .getByTitle(/^Close the plan column/)
    .click()
  const col2 = await openPlanColumn(page, true)
  await col2.getByTitle(/^Dispatch to the coding agent/).click()
  await col2.getByTitle(/^Confirm dispatch/).click()
  await expect.poll(() => bodies.length).toBe(2)
  expect(bodies[1]).not.toHaveProperty('model')
})

test('invalid_model dispatch error surfaces inline @fast', async ({
  page,
}) => {
  await seed(page, { model: 'opus' })
  await page.route(
    (url) => url.pathname === '/agent/dispatch',
    (route) =>
      route.fulfill({
        status: 400,
        json: {
          detail: {
            error: 'invalid_model',
            agent: 'devin',
            model: 'swe-2',
            valid: ['swe-1'],
            message: 'unknown model swe-2 for devin',
          },
        },
      })
  )
  await openApp(page)
  const col = await openPlanColumn(page)
  await col.getByTitle(/^Model - /).click()
  await col
    .getByTestId('model-menu')
    .getByRole('button', { name: 'SWE 2' })
    .click()
  await col.getByTitle(/^Dispatch to the coding agent/).click()
  await col.getByTitle(/^Confirm dispatch/).click()
  await expect(col.getByTestId('dispatch-feedback')).toContainText(
    'Dispatch foo plan failed: unknown model swe-2 for devin'
  )
})

test('session list shows the model; chat header switches it @fast', async ({
  page,
}) => {
  const current = { model: 'opus' as string | null }
  const posts: unknown[] = []
  let busy = false
  await seed(page, current)
  await page.route(
    (url) => url.pathname === `/agent/agents/sessions/${BLUE_ID}/model`,
    (route) => {
      const body = route.request().postDataJSON() as { model: string }
      posts.push(body)
      if (busy) {
        return route.fulfill({
          status: 409,
          json: {
            detail: {
              error: 'session_busy',
              message: 'session has a turn in flight',
            },
          },
        })
      }
      current.model = body.model
      return route.fulfill({
        json: { blue_id: BLUE_ID, model: body.model, applied: 'reconnect' },
      })
    }
  )
  await openApp(page)
  await page.getByTitle(/^Agents —/).first().click()
  const row = page.locator('aside li', { hasText: 'foo plan' })
  await expect(row.getByTestId('agent-session-model')).toHaveText('· opus')

  await row.getByTitle(/agent chat/).click()
  // The chat docks as a column — the model picker sits in the expanded
  // header, one click deep behind the slim bar.
  await page.getByTestId('agent-chat-headerbar').click()
  const select = page.getByTestId('agent-model-select')
  await expect(select).toHaveValue('opus')
  await select.selectOption('sonnet')
  await expect.poll(() => posts).toEqual([{ model: 'sonnet' }])
  await expect(
    page.locator('[data-testid="toast"]', { hasText: /Model → sonnet/ })
  ).toBeVisible()
  await expect(select).toHaveValue('sonnet')

  // A busy claude session refuses — toast, select snaps back.
  busy = true
  await select.selectOption('opus')
  await expect(
    page.locator('[data-testid="toast"]', {
      hasText: /session has a turn in flight/,
    })
  ).toBeVisible()
  await expect(select).toHaveValue('sonnet')
})

test('null model renders no micro-label @fast', async ({ page }) => {
  await seed(page, { model: null })
  await openApp(page)
  await page.getByTitle(/^Agents —/).first().click()
  const row = page.locator('aside li', { hasText: 'foo plan' })
  await expect(row).toBeVisible()
  await expect(row.getByTestId('agent-session-model')).toHaveCount(0)
})
