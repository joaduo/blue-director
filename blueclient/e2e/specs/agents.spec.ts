/** The agents drawer's state dot follows live bus transitions — a
 * done session messaged again (`agent_resumed`) flips back to
 * "running" without a reload, and `agent_finished` flips it back.
 * Sessions are faked over REST: the e2e stack runs no blue-agent
 * sidecar, so `/agents/sessions` answers what the test seeds. */
import { test, expect } from '../fixtures'
import { openApp } from '../helpers'

const BLUE_ID = 'devin-alpha-0001'

function session(state: string, done: boolean) {
  return {
    dispatch_id: 'disp0001',
    blue_id: BLUE_ID,
    agent: 'devin',
    project: 'proj',
    name: 'alpha-work',
    title: null,
    plan_path: null,
    state,
    pending_permission: false,
    usage: null,
    last_activity: 1794900000,
    done,
    created_at: 1794900000,
  }
}

test('session dot follows live state events @fast', async ({
  page,
  bus,
}) => {
  let current = session('idle', true)
  await page.route(
    (url) => url.pathname === '/agent/agents/sessions',
    (route) => route.fulfill({ json: { sessions: [current] } })
  )
  await openApp(page)
  await page.getByTitle(/^Agents —/).first().click()
  const row = page.locator('aside li', { hasText: 'alpha-work' })
  const dot = row.locator('span.h-2.w-2').first()
  await expect(dot).toHaveClass(/bg-emerald-400/)

  // The secretary's agent_message woke the session — the dot must
  // return to "running" without a reload.
  current = session('running', false)
  bus.emit('agent_resumed', {
    dispatch_id: 'disp0001',
    blue_id: BLUE_ID,
    agent: 'devin',
    project: 'proj',
    state: 'running',
  })
  await expect(dot).toHaveClass(/bg-amber-400/)

  // Turn end flips it back to the rest color.
  current = session('idle', true)
  bus.emit('agent_finished', {
    dispatch_id: 'disp0001',
    blue_id: BLUE_ID,
    agent: 'devin',
    project: 'proj',
    state: 'idle',
    exit_kind: 'turn_result',
  })
  await expect(dot).toHaveClass(/bg-emerald-400/)
})

test('sort menu reorders the session list @fast', async ({ page }) => {
  // All sessions share agent/done/conversation so only the criterion
  // orders them — grouping toggles (all on) are no-ops here.
  const sessions = [
    { ...session('idle', true), blue_id: 's1', name: 'zebra', created_at: 100, last_activity: 200 },
    { ...session('idle', true), blue_id: 's2', name: 'apple', created_at: 200, last_activity: 100 },
    { ...session('idle', true), blue_id: 's3', name: 'mango', created_at: 300, last_activity: 300 },
  ]
  await page.route(
    (url) => url.pathname === '/agent/agents/sessions',
    (route) => route.fulfill({ json: { sessions } })
  )
  await openApp(page)
  await page.getByTitle(/^Agents —/).first().click()
  const titles = page.locator('aside li span.truncate')
  // Default criterion is dispatch order (created_at ascending).
  await expect(titles).toHaveText(['zebra', 'apple', 'mango'])

  await page.getByTitle(/^Sort & group/).click()
  await page.getByRole('button', { name: 'Name', exact: true }).click()
  await expect(titles).toHaveText(['apple', 'mango', 'zebra'])

  await page.getByTitle(/^Sort & group/).click()
  await page
    .getByRole('button', { name: 'Last activity', exact: true })
    .click()
  await expect(titles).toHaveText(['mango', 'zebra', 'apple'])
})

test('sort direction flips the session order @fast', async ({
  page,
}) => {
  const sessions = [
    { ...session('idle', true), blue_id: 's1', name: 'zebra', created_at: 100, last_activity: 200 },
    { ...session('idle', true), blue_id: 's2', name: 'apple', created_at: 200, last_activity: 100 },
    { ...session('idle', true), blue_id: 's3', name: 'mango', created_at: 300, last_activity: 300 },
  ]
  await page.route(
    (url) => url.pathname === '/agent/agents/sessions',
    (route) => route.fulfill({ json: { sessions } })
  )
  await openApp(page)
  await page.getByTitle(/^Agents —/).first().click()
  const titles = page.locator('aside li span.truncate')
  // Dispatch order ascending is the natural default.
  await expect(titles).toHaveText(['zebra', 'apple', 'mango'])

  // The direction entry reports the state in force — dispatch's
  // natural order is ascending, so the first click flips to desc.
  // The menu stays open on a flip, so Name can be picked right after.
  await page.getByTitle(/^Sort & group/).click()
  await page.getByRole('button', { name: 'Ascending', exact: true }).click()
  await expect(titles).toHaveText(['mango', 'apple', 'zebra'])
  await page.getByRole('button', { name: 'Name', exact: true }).click()
  await expect(titles).toHaveText(['zebra', 'mango', 'apple'])

  await page.getByTitle(/^Sort & group/).click()
  await page.getByRole('button', { name: 'Descending', exact: true }).click()
  await expect(titles).toHaveText(['apple', 'mango', 'zebra'])
})

test('done session row offers two-step merge to main @fast', async ({
  page,
}) => {
  const done = { ...session('idle', true), checkout: '/checkouts/proj-1' }
  const running = {
    ...session('running', false),
    blue_id: 'devin-beta-0002',
    name: 'beta-work',
  }
  await page.route(
    (url) => url.pathname === '/agent/agents/sessions',
    (route) => route.fulfill({ json: { sessions: [done, running] } })
  )
  let calls = 0
  await page.route(
    (url) => url.pathname === `/agent/agents/sessions/${BLUE_ID}/merge`,
    (route) => {
      calls++
      route.fulfill({ json: { synced: true } })
    }
  )
  await openApp(page)
  await page.getByTitle(/^Agents —/).first().click()

  // Running rows keep the interrupt icon — no merge affordance.
  const runningRow = page.locator('aside li', { hasText: 'beta-work' })
  await expect(
    runningRow.getByTitle(/^Interrupt current turn/)
  ).toBeVisible()
  await expect(runningRow.getByTitle(/merge/i)).toBeHidden()

  const row = page.locator('aside li', { hasText: 'alpha-work' })
  await row.getByTitle(/^Merge to main/).click()
  await expect(row.getByTitle(/^Confirm merge/)).toBeVisible()
  expect(calls).toBe(0)

  await Promise.all([
    page.waitForRequest(
      (r) =>
        r.method() === 'POST' &&
        r.url().includes(`/agents/sessions/${BLUE_ID}/merge`)
    ),
    row.getByTitle(/^Confirm merge/).click(),
  ])
  expect(calls).toBe(1)
  // The merged row stops offering the button.
  await expect(row.getByTitle(/merge/i)).toBeHidden()
})

test('search filters sessions by title, plan name and agent @fast', async ({
  page,
}) => {
  const sessions = [
    { ...session('idle', true), blue_id: 's1', name: 'zebra', agent: 'devin', created_at: 100 },
    { ...session('idle', true), blue_id: 's2', name: 'apple', agent: 'claude', created_at: 200 },
    {
      ...session('idle', true),
      blue_id: 's3',
      name: 'backend-work',
      agent: 'devin',
      created_at: 300,
      plan_path: '/checkout/.plans/roadmap-v2.md',
    },
  ]
  await page.route(
    (url) => url.pathname === '/agent/agents/sessions',
    (route) => route.fulfill({ json: { sessions } })
  )
  await openApp(page)
  await page.getByTitle(/^Agents —/).first().click()
  const drawer = page.locator('aside').first()
  const titles = drawer.locator('li span.truncate')
  // Agent grouping (default on) sorts "claude" before "devin"; the
  // plan-assigned session's title is its plan's display name.
  await expect(titles).toHaveText(['apple', 'zebra', 'roadmap v2'])

  await page.getByTitle(/^Search sessions/).click()
  const input = page.getByPlaceholder(/Filter by title or agent/)
  await input.fill('claude')
  await expect(titles).toHaveText(['apple'])

  await input.fill('zebra')
  await expect(titles).toHaveText(['zebra'])

  // Partial plan-name matching — the query hits the plan's display
  // name, not the session's own name.
  await input.fill('roadmap')
  await expect(titles).toHaveText(['roadmap v2'])

  await input.fill('zzz')
  await expect(drawer).toContainText('No sessions match the filter.')

  // Esc closes the field and clears the query.
  await input.press('Escape')
  await expect(input).not.toBeVisible()
  await expect(titles).toHaveText(['apple', 'zebra', 'roadmap v2'])
})

test('view assigned plan opens a column right of the drawer @fast', async ({
  page,
}) => {
  const s = {
    ...session('idle', true),
    plan_path: '/checkout/.plans/foo-plan.md',
  }
  await page.route(
    (url) => url.pathname === '/agent/agents/sessions',
    (route) => route.fulfill({ json: { sessions: [s] } })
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
                  path: 'docs/plans/conv-1/foo-plan.md',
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
  await openApp(page)
  await page.getByTitle(/^Agents —/).first().click()
  // The session's row title is its plan's display name.
  const drawer = page.locator('aside').first()
  const row = drawer.locator('li', { hasText: 'foo plan' })
  await row.getByTitle(/^View assigned plan/).click()
  // A second column opens right of the drawer — the list stays put.
  const asides = page.locator('aside')
  await expect(asides).toHaveCount(2)
  await expect(drawer.locator('li', { hasText: 'foo plan' })).toBeVisible()
  await expect(asides.nth(1)).toContainText('Do things.')
  // The column's X closes it; the drawer is still there.
  await asides.nth(1).getByTitle(/^Close/).click()
  await expect(asides).toHaveCount(1)
  await expect(drawer.locator('li', { hasText: 'foo plan' })).toBeVisible()
})
