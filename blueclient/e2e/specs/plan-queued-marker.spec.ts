/** Unified queued plan status markers: a draft waiting in a plan
 * queue carries the shared grey circled ListOrdered badge on every
 * plan surface — the plans drawer's Drafts tab, the conversations
 * drawer's plan branch and the plan detail column — not just the
 * Queues tab. Queue entries store absolute plan_paths, so matching
 * is by path suffix; same-named drafts in other dirs never match.
 * A pending entry also outranks a stale terminal dispatch dot. Plan
 * list, queues and the bus-driven refresh are faked per test. */
import type { Page } from '@playwright/test'
import { test, expect } from '../fixtures'
import { api, openApp } from '../helpers'

const plan = (
  name: string,
  dispatch: Record<string, unknown> | null = null
) => ({
  path: `docs/plans/${name}`,
  name,
  modified: '2026-01-01T00:00:00',
  dispatch,
})

const entry = (
  id: string,
  planPath: string,
  status: string,
  extra: Record<string, unknown> = {}
) => ({
  id,
  plan_path: planPath,
  project: 'proj',
  checkout: 'main',
  status,
  ...extra,
})

const lane = (entries: Record<string, unknown>[]) => ({
  key: 'proj:main',
  project: 'proj',
  checkout: 'main',
  pending: entries.filter((e) => e.status === 'pending').length,
  entries,
})

/** `/agent/plans` serving `plans` under the current conversation's
 * group (Drafts tab needs `current`, the drawer branch needs `ref`). */
async function seedPlans(
  page: Page,
  plans: ReturnType<typeof plan>[]
) {
  const { ref } = await api.get<{ ref: string }>('/session')
  await page.route(
    (url) => url.pathname.startsWith('/agent/plans'),
    (route) => {
      const url = new URL(route.request().url())
      if (url.pathname === '/agent/plans')
        return route.fulfill({
          json: {
            groups: [
              {
                key: 'g1',
                label: 'conv',
                ref,
                current: true,
                plans,
              },
            ],
          },
        })
      return route.fulfill({
        json: {
          name: url.pathname.slice('/agent/plans/'.length),
          content: '# Plan\n',
        },
      })
    }
  )
}

/** `/agent/plan-queues` — the route reads `payload` per request, so a
 * test can mutate it and re-emit `plan_queue_changed` to refresh. */
async function seedQueues(page: Page, payload: { current: unknown }) {
  return page.route(
    (url) => url.pathname === '/agent/plan-queues',
    (route) => {
      if (route.request().method() !== 'GET') return route.fallback()
      return route.fulfill({ json: payload.current })
    }
  )
}

async function openPlansDrawer(page: Page) {
  await openApp(page)
  await page.getByTitle(/^Plan drafts — preview and dispatch/).click()
  return page.locator('aside').first()
}

const marker = (scope: ReturnType<Page['locator']>) =>
  scope.getByTestId('plan-queued-marker')

test('drafts tab: a pending queue entry marks the draft queued @fast', async ({
  page,
}) => {
  await seedPlans(page, [plan('conv-1/queued.md')])
  const queues = {
    current: {
      queues: [
        lane([
          entry('e1', 'docs/plans/other.md', 'dispatched', {
            phase: 'running',
          }),
          entry('e2', 'docs/plans/conv-1/queued.md', 'pending'),
        ]),
      ],
    },
  }
  await seedQueues(page, queues)

  const drawer = await openPlansDrawer(page)
  const row = drawer.locator('li', { hasText: 'queued.md' })
  // No dispatch on the draft — the marker still shows queued.
  await expect(marker(row)).toBeVisible()
  await expect(marker(row)).toHaveAttribute(
    'title',
    'Queued — position 1 on proj · main'
  )
})

test('conversations drawer plan branch carries the same marker @fast', async ({
  page,
}) => {
  await seedPlans(page, [plan('conv-1/queued.md')])
  await seedQueues(page, {
    current: {
      queues: [
        lane([entry('e1', 'docs/plans/conv-1/queued.md', 'pending')]),
      ],
    },
  })
  await openApp(page)

  await page
    .getByTitle(/^Secretary — conversations, list, resume, rename/)
    .click()
  const drawer = page.locator('aside').first()
  // The current conversation's plan branch opens expanded.
  const row = drawer.locator('li', { hasText: 'queued.md' })
  await expect(marker(row)).toBeVisible()
  await expect(marker(row)).toHaveAttribute(
    'title',
    'Queued — position 1 on proj · main'
  )
})

test('plan detail column carries the marker next to the title @fast', async ({
  page,
}) => {
  await seedPlans(page, [plan('conv-1/queued.md')])
  await seedQueues(page, {
    current: {
      queues: [
        lane([entry('e1', 'docs/plans/conv-1/queued.md', 'pending')]),
      ],
    },
  })

  const drawer = await openPlansDrawer(page)
  await drawer.locator('li', { hasText: 'queued.md' }).click()
  const col = page.locator('aside').nth(1)
  await expect(col.getByTestId('plan-detail-name')).toBeVisible()
  await expect(marker(col)).toBeVisible()
})

test('absolute queue paths match by suffix; basenames never do @fast', async ({
  page,
}) => {
  await seedPlans(page, [
    plan('conv-1/shared.md'),
    plan('conv-2/shared.md'),
  ])
  await seedQueues(page, {
    current: {
      queues: [
        lane([
          // The server stores the resolved absolute path — it still
          // lands on conv-1's base-relative PlanInfo.path.
          entry('e1', '/home/u/repo/docs/plans/conv-1/shared.md', 'pending', {
            enqueued_at: '2026-01-01T00:00:00Z',
          }),
          // A bare basename matches neither draft's path.
          entry('e2', 'shared.md', 'pending', {
            enqueued_at: '2026-01-02T00:00:00Z',
          }),
        ]),
      ],
    },
  })

  const drawer = await openPlansDrawer(page)
  const rows = drawer.locator('li', { hasText: 'shared.md' })
  await expect(rows).toHaveCount(2)
  await expect(marker(rows.first())).toBeVisible()
  await expect(marker(rows.first())).toHaveAttribute(
    'title',
    'Queued — position 1 on proj · main'
  )
  await expect(marker(rows.nth(1))).toHaveCount(0)
})

test('two pending entries expose their lane position in the tip @fast', async ({
  page,
}) => {
  await seedPlans(page, [
    plan('conv-1/first.md'),
    plan('conv-1/second.md'),
  ])
  await seedQueues(page, {
    current: {
      queues: [
        lane([
          entry('e1', 'docs/plans/conv-1/first.md', 'pending', {
            enqueued_at: '2026-01-01T00:00:00Z',
          }),
          entry('e2', 'docs/plans/conv-1/second.md', 'pending', {
            enqueued_at: '2026-01-02T00:00:00Z',
          }),
        ]),
      ],
    },
  })

  const drawer = await openPlansDrawer(page)
  await expect(
    drawer.getByTitle('Queued — position 1 on proj · main', { exact: true })
  ).toBeVisible()
  await expect(
    drawer.getByTitle('Queued — position 2 on proj · main', { exact: true })
  ).toBeVisible()
})

test('queued badge flips to the running dot on plan_queue_changed @fast', async ({
  page,
  bus,
}) => {
  await seedPlans(page, [plan('conv-1/queued.md')])
  const queues = {
    current: {
      queues: [
        lane([entry('e1', 'docs/plans/conv-1/queued.md', 'pending')]),
      ],
    },
  }
  await seedQueues(page, queues)

  const drawer = await openPlansDrawer(page)
  const row = drawer.locator('li', { hasText: 'queued.md' })
  await expect(marker(row)).toBeVisible()

  // The entry starts dispatching — the bus event re-reads the lanes
  // and the row swaps the queued badge for the running dot.
  queues.current = {
    queues: [
      lane([
        entry('e1', 'docs/plans/conv-1/queued.md', 'dispatched', {
          phase: 'running',
        }),
      ]),
    ],
  }
  bus.emit('plan_queue_changed', {})
  await expect(marker(row)).toHaveCount(0)
  await expect(row.getByTitle('dispatched', { exact: true })).toBeVisible()
})

test('queues tab rows share the marker; terminal entries keep the dot @fast', async ({
  page,
}) => {
  await seedPlans(page, [])
  await seedQueues(page, {
    current: {
      queues: [
        lane([
          entry('e1', 'docs/plans/running.md', 'dispatched', {
            phase: 'running',
          }),
          entry('e2', 'docs/plans/waiting.md', 'pending'),
          entry('e3', 'docs/plans/landed.md', 'done', { phase: 'done' }),
        ]),
      ],
    },
  })

  const drawer = await openPlansDrawer(page)
  await drawer.getByRole('button', { name: /^Queues/ }).click()
  await expect(marker(drawer)).toHaveCount(1)
  await expect(
    drawer.getByTitle('Queued — position 1 on proj · main', { exact: true })
  ).toBeVisible()
  await expect(
    drawer.getByTitle('dispatched', { exact: true })
  ).toBeVisible()
  await expect(drawer.getByTitle('done', { exact: true })).toBeVisible()
})

test('a re-enqueued draft shows the queued badge over the stale done dot @fast', async ({
  page,
}) => {
  await seedPlans(page, [
    plan('conv-1/again.md', {
      id: 'disp-1',
      done: true,
      state: 'idle',
      agent: 'devin',
      blue_id: 'blue-again',
    }),
  ])
  await seedQueues(page, {
    current: {
      queues: [
        lane([
          // The old run's terminal record, then the re-enqueue.
          entry('e1', 'docs/plans/conv-1/again.md', 'done', {
            phase: 'done',
            enqueued_at: '2026-01-01T00:00:00Z',
          }),
          entry('e2', 'docs/plans/conv-1/again.md', 'pending', {
            enqueued_at: '2026-01-02T00:00:00Z',
          }),
        ]),
      ],
    },
  })

  const drawer = await openPlansDrawer(page)
  const row = drawer.locator('li', { hasText: 'again.md' })
  await expect(marker(row)).toBeVisible()
  await expect(marker(row)).toHaveAttribute(
    'title',
    'Queued — position 1 on proj · main'
  )
  // The finished dispatch's emerald dot is gone — queued wins.
  await expect(row.locator('.bg-emerald-400')).toHaveCount(0)
})
