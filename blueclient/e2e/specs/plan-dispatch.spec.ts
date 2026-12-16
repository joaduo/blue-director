/** Plan detail dispatch controls: dispatch stays two-step and
 * enqueue posts the plan onto its selected project in one click (the
 * server resolves the lane, chains behind live work or auto-dispatches
 * when idle) — the icon-only buttons hold with a spinner while the
 * request is in flight and the outcome lands inline under the
 * controls, never the bottom-right toast. Plan list, queues and the
 * dispatch/enqueue endpoints are faked per test. */
import type { Page } from '@playwright/test'
import { test, expect } from '../fixtures'
import { openApp } from '../helpers'

const PLAN = {
  path: 'docs/plans/conv-1/foo-plan.md',
  name: 'conv-1/foo-plan.md',
  modified: '2026-01-01T00:00:00',
  project: 'proj1',
  dispatch: null,
}

/** One live lane (dispatched head + a waiting entry) and one stopped
 * lane (failed head — not a running worker, must not be offered). */
const LANES = {
  queues: [
    {
      key: 'proj1:main',
      project: 'proj1',
      checkout: 'main',
      pending: 1,
      entries: [
        {
          id: 'e1',
          plan_path: 'docs/plans/other.md',
          project: 'proj1',
          checkout: 'main',
          status: 'dispatched',
          phase: 'running',
        },
        {
          id: 'e2',
          plan_path: 'docs/plans/later.md',
          project: 'proj1',
          checkout: 'main',
          status: 'pending',
        },
      ],
    },
    {
      key: 'proj1:proj1-2',
      project: 'proj1',
      checkout: 'proj1-2',
      pending: 1,
      entries: [
        {
          id: 'e3',
          plan_path: 'docs/plans/dead.md',
          project: 'proj1',
          checkout: 'proj1-2',
          status: 'failed',
        },
        {
          id: 'e4',
          plan_path: 'docs/plans/stuck.md',
          project: 'proj1',
          checkout: 'proj1-2',
          status: 'pending',
        },
      ],
    },
  ],
}

async function seed(
  page: Page,
  opts: { queues?: unknown; backends?: unknown; models?: unknown } = {}
) {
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
    (url) => url.pathname === '/agent/projects',
    (route) =>
      route.fulfill({
        json: { projects: [{ name: 'proj1', path: '/tmp/proj1' }] },
      })
  )
  // A single backend + no model catalog keeps the pickers hidden and
  // the request bodies deterministic — tests can override both.
  await page.route(
    (url) => url.pathname === '/agent/agents/backends',
    (route) =>
      route.fulfill({
        json: opts.backends ?? { enabled: ['echo'], default: 'echo' },
      })
  )
  await page.route(
    (url) => url.pathname === '/agent/agents/models',
    (route) => route.fulfill({ json: opts.models ?? { models: {} } })
  )
  await page.route(
    (url) => url.pathname === '/agent/plan-queues',
    (route) => {
      if (route.request().method() !== 'GET') return route.fallback()
      return route.fulfill({ json: opts.queues ?? { queues: [] } })
    }
  )
}

async function openDetail(page: Page) {
  await openApp(page)
  await page.getByTitle(/^Plan drafts — preview and dispatch/).click()
  await page
    .locator('aside')
    .first()
    .locator('li', { hasText: 'foo-plan.md' })
    .click()
  return page.locator('aside').nth(1)
}

test('dispatch confirms, holds with a spinner and reports inline @fast', async ({
  page,
}) => {
  await seed(page, { queues: LANES })
  let dispatched: Record<string, unknown> | undefined
  let release!: () => void
  const gate = new Promise<void>((r) => (release = r))
  await page.route(
    (url) => url.pathname === '/agent/dispatch',
    async (route) => {
      dispatched = route.request().postDataJSON()
      await gate
      return route.fulfill({
        json: { dispatch_id: 'd1', blue_id: 'blue-1' },
      })
    }
  )

  const col = await openDetail(page)
  const dispatchBtn = col.getByTitle(/dispatch to the coding agent/i)
  await dispatchBtn.click()
  await col.getByTitle(/^Confirm dispatch/).click()

  // In flight: spinner next to the controls, both actions held (the
  // pending status line adds a second spinner — the first is the
  // button-area one).
  await expect(dispatchBtn).toBeDisabled()
  await expect(col.getByTitle(/^Enqueue/)).toBeDisabled()
  await expect(col.locator('svg.animate-spin').first()).toBeVisible()

  release()
  await expect(col.getByTestId('dispatch-feedback')).toContainText(
    'Dispatched foo plan → proj1'
  )
  expect(dispatched).toMatchObject({
    plan_path: PLAN.path,
    project: 'proj1',
  })
  // The tracked op also reports as a top-center success toast.
  await expect(
    page.locator('[data-testid="toast"]', {
      hasText: 'Dispatched foo plan',
    })
  ).toBeVisible()
})

test('enqueue queues the plan onto its project in one click @fast', async ({
  page,
}) => {
  await seed(page, { queues: LANES })
  let enqueued: Record<string, unknown> | undefined
  let release!: () => void
  const gate = new Promise<void>((r) => (release = r))
  await page.route(
    (url) => url.pathname === '/agent/plan-queues',
    async (route) => {
      if (route.request().method() !== 'POST') return route.fallback()
      enqueued = route.request().postDataJSON()
      await gate
      return route.fulfill({
        json: { queued: true, key: 'proj1:main', position: 2 },
      })
    }
  )

  const col = await openDetail(page)
  const enqueueBtn = col.getByTitle(/^Enqueue on proj1/)
  await enqueueBtn.click()

  // In flight: the button holds until the request answers.
  await expect(enqueueBtn).toBeDisabled()
  release()
  await expect(col.getByTestId('dispatch-feedback')).toContainText(
    'foo plan: queued on proj1:main'
  )
  // Project-only enqueue — the server resolves the checkout itself.
  expect(enqueued).toEqual({
    plan_path: PLAN.path,
    project: 'proj1',
  })
})

test('a failed dispatch shows the error inline in the same spot @fast', async ({
  page,
}) => {
  await seed(page, { queues: LANES })
  await page.route(
    (url) => url.pathname === '/agent/dispatch',
    (route) =>
      route.fulfill({
        status: 409,
        json: {
          detail: { error: 'project_busy', message: 'checkout is busy' },
        },
      })
  )

  const col = await openDetail(page)
  await col.getByTitle(/^Dispatch to the coding agent/).click()
  await col.getByTitle(/^Confirm dispatch/).click()
  await expect(col.getByTestId('dispatch-feedback')).toContainText(
    'Dispatch foo plan failed: checkout is busy'
  )
})

test('enqueue posts project, backend and model with no running lane @fast', async ({
  page,
}) => {
  await seed(page, {
    backends: { enabled: ['echo', 'devin'], default: 'echo' },
    models: {
      models: {
        devin: {
          models: [
            { value: 'swe-1', name: 'SWE 1' },
            { value: 'swe-2', name: 'SWE 2' },
          ],
          default: 'swe-1',
          live_switch: true,
        },
      },
    },
  })
  let enqueued: Record<string, unknown> | undefined
  await page.route(
    (url) => url.pathname === '/agent/plan-queues',
    (route) => {
      if (route.request().method() !== 'POST') return route.fallback()
      enqueued = route.request().postDataJSON()
      // Idle lane — the server auto-dispatches instead of queueing.
      return route.fulfill({
        json: { queued: true, key: 'proj1:main', dispatched: true },
      })
    }
  )

  const col = await openDetail(page)
  // No running lane exists, yet the associated project arms Enqueue.
  const enqueueBtn = col.getByTitle(/^Enqueue on proj1/)
  await expect(enqueueBtn).toBeEnabled()

  // Pick the non-default backend + a model — both ride the request.
  await col.getByTitle(/^Coding-agent backend/).click()
  await col
    .getByTestId('backend-menu')
    .getByRole('button', { name: 'devin' })
    .click()
  await col.getByTitle(/^Model - /).click()
  await col
    .getByTestId('model-menu')
    .getByRole('button', { name: 'SWE 2' })
    .click()

  await enqueueBtn.click()
  await expect.poll(() => enqueued).toEqual({
    plan_path: PLAN.path,
    project: 'proj1',
    agent: 'devin',
    model: 'swe-2',
  })
  // The auto-dispatch outcome surfaces as dispatched, not queued.
  await expect(col.getByTestId('dispatch-feedback')).toContainText(
    'foo plan: dispatched on proj1:main'
  )
})

test('controls are icon-first — no text labels, tips carry the words @fast', async ({
  page,
}) => {
  await seed(page, { queues: LANES })
  const col = await openDetail(page)

  // No "Project" label — the dropdown itself shows the association.
  await expect(col.locator('label')).toHaveCount(0)
  await expect(col.getByTitle(/^Associated project/)).toHaveValue('proj1')

  // Enqueue + dispatch are icon-only; their tooltips carry the words.
  const enqueueBtn = col.getByTitle(/^Enqueue on proj1/)
  await expect(enqueueBtn).toHaveText('')
  await expect(enqueueBtn.locator('svg')).toBeVisible()
  const dispatchBtn = col.getByTitle(/^Dispatch to the coding agent/)
  await expect(dispatchBtn).toHaveText('')
  await expect(dispatchBtn.locator('svg')).toBeVisible()

  // Two-step arming is the existing badge pattern: color + `?` + tip.
  await dispatchBtn.click()
  const armed = col.getByTitle(/^Confirm dispatch/)
  await expect(armed.locator('span')).toHaveText('?')
})

test('queues tab: pending rows carry the circled badge, others a dot @fast', async ({
  page,
}) => {
  await seed(page, { queues: LANES })
  await openApp(page)
  await page.getByTitle(/^Plan drafts — preview and dispatch/).click()
  const drawer = page.locator('aside').first()
  await drawer.getByRole('button', { name: /^Queues/ }).click()

  // Both lanes hold one pending entry — each first in its lane, so two
  // "position 1" badges on their own lanes and nothing else.
  await expect(
    drawer.getByTitle('Queued — position 1 on proj1 · main', {
      exact: true,
    })
  ).toBeVisible()
  await expect(
    drawer.getByTitle('Queued — position 1 on proj1 · proj1-2', {
      exact: true,
    })
  ).toBeVisible()
  await expect(drawer.getByTitle(/^Queued — position/)).toHaveCount(2)
  // Dispatched/failed entries keep the plain status dot.
  await expect(
    drawer.getByTitle('dispatched', { exact: true })
  ).toBeVisible()
  await expect(drawer.getByTitle('failed', { exact: true })).toBeVisible()
})
