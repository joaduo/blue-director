/** Merge button on plan rows: once a plan's dispatch finishes
 * successfully (`done` + `idle`, work not on main yet) every plan row
 * surface carries the two-step session merge — plans drawer drafts,
 * the conversations drawer's plan branch and the plan detail column —
 * and a `done`-but-unmerged queue entry keeps its button too. Plan
 * list, queues and the merge endpoint are faked per test. */
import type { Page } from '@playwright/test'
import { test, expect } from '../fixtures'
import { api, openApp } from '../helpers'

const BLUE_ID = 'devin-plan-merge-1'

const dispatch = (
  state: string,
  done = true,
  blue_id: string | null = BLUE_ID
) => ({
  id: `disp-${state}`,
  done,
  state,
  agent: 'devin',
  blue_id,
})

const plan = (name: string, d: ReturnType<typeof dispatch> | null) => ({
  path: `docs/plans/${name}`,
  name,
  modified: '2026-01-01T00:00:00',
  dispatch: d,
})

const MERGE_TIP = /^Merge to main — lands this plan/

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

function seedQueues(page: Page, queues: unknown = { queues: [] }) {
  return page.route(
    (url) => url.pathname === '/agent/plan-queues',
    (route) => {
      if (route.request().method() !== 'GET') return route.fallback()
      return route.fulfill({ json: queues })
    }
  )
}

/** The detail column's action row renders only when a project (or a
 * backend/model picker) exists — seed one project, no pickers. */
async function seedProject(page: Page) {
  await page.route(
    (url) => url.pathname === '/agent/projects',
    (route) =>
      route.fulfill({
        json: { projects: [{ name: 'proj', path: '/tmp/proj' }] },
      })
  )
  await page.route(
    (url) => url.pathname === '/agent/agents/backends',
    (route) => route.fulfill({ json: { enabled: ['echo'], default: 'echo' } })
  )
  await page.route(
    (url) => url.pathname === '/agent/agents/models',
    (route) => route.fulfill({ json: { models: {} } })
  )
}

async function openPlansDrawer(page: Page) {
  await openApp(page)
  await page.getByTitle(/^Plan drafts — preview and dispatch/).click()
  return page.locator('aside').first()
}

test('plan row merge arms, then posts the session merge @fast', async ({
  page,
}) => {
  await seedPlans(page, [plan('g1/done.md', dispatch('idle'))])
  await seedQueues(page)
  let merged = 0
  await page.route(
    (url) => url.pathname === `/agent/agents/sessions/${BLUE_ID}/merge`,
    (route) => {
      merged++
      return route.fulfill({ json: { state: 'merged' } })
    }
  )

  const drawer = await openPlansDrawer(page)
  const mergeBtn = drawer.getByTitle(MERGE_TIP)
  await expect(mergeBtn).toBeVisible()

  // First click arms — nothing is posted yet.
  await mergeBtn.click()
  await expect(drawer.getByTitle(/^Confirm merge/)).toBeVisible()
  expect(merged).toBe(0)

  await drawer.getByTitle(/^Confirm merge/).click()
  await expect
    .poll(() => merged)
    .toBe(1)
  await expect(
    page.getByText(/merged to the main repo/).first()
  ).toBeVisible()
  // A merged session hides the button until the queue re-probe agrees.
  await expect(drawer.getByTitle(MERGE_TIP)).toHaveCount(0)
})

test('conversations drawer plan branch carries the same merge @fast', async ({
  page,
}) => {
  await seedPlans(page, [plan('g1/done.md', dispatch('idle'))])
  await seedQueues(page)
  await openApp(page)

  await page
    .getByTitle(/^Secretary — conversations, list, resume, rename/)
    .click()
  const drawer = page.locator('aside').first()
  // The current conversation's plan branch opens expanded; the row's
  // merge button sits between open-chat and delete.
  await expect(drawer.getByTitle(MERGE_TIP)).toBeVisible()
})

test('plan detail column carries the merge button @fast', async ({
  page,
}) => {
  await seedPlans(page, [plan('g1/done.md', dispatch('idle'))])
  await seedQueues(page)
  await seedProject(page)
  let merged = 0
  await page.route(
    (url) => url.pathname === `/agent/agents/sessions/${BLUE_ID}/merge`,
    (route) => {
      merged++
      return route.fulfill({ json: { state: 'merged' } })
    }
  )

  const drawer = await openPlansDrawer(page)
  await drawer.locator('li', { hasText: 'done.md' }).click()
  const col = page.locator('aside').nth(1)
  const mergeBtn = col.getByTitle(MERGE_TIP)
  await expect(mergeBtn).toBeVisible()
  await mergeBtn.click()
  await col.getByTitle(/^Confirm merge/).click()
  await expect.poll(() => merged).toBe(1)
})

test('unfinished and unsuccessful dispatches show no merge @fast', async ({
  page,
}) => {
  await seedPlans(page, [
    plan('g1/running.md', dispatch('running', false)),
    plan('g1/errored.md', dispatch('error')),
    plan('g1/stopped.md', dispatch('interrupted')),
    plan('g1/none.md', null),
  ])
  await seedQueues(page)

  const drawer = await openPlansDrawer(page)
  await expect(drawer.locator('li', { hasText: 'running.md' })).toBeVisible()
  await expect(drawer.getByTitle(MERGE_TIP)).toHaveCount(0)
})

test('a queue-flagged merged session hides the plan-row button @fast', async ({
  page,
}) => {
  await seedPlans(page, [plan('g1/done.md', dispatch('idle'))])
  await seedQueues(page, {
    queues: [
      {
        key: 'proj:main',
        project: 'proj',
        checkout: 'main',
        pending: 0,
        entries: [
          {
            id: 'e1',
            plan_path: 'docs/plans/g1/done.md',
            project: 'proj',
            checkout: 'main',
            status: 'done',
            phase: 'done',
            blue_id: BLUE_ID,
            merged: true,
          },
        ],
      },
    ],
  })

  const drawer = await openPlansDrawer(page)
  await expect(drawer.locator('li', { hasText: 'done.md' })).toBeVisible()
  await expect(drawer.getByTitle(MERGE_TIP)).toHaveCount(0)
})

test('queues tab: a done-but-unmerged entry keeps its merge @fast', async ({
  page,
}) => {
  await seedPlans(page, [])
  await seedQueues(page, {
    queues: [
      {
        key: 'proj:main',
        project: 'proj',
        checkout: 'main',
        pending: 0,
        entries: [
          {
            id: 'e1',
            plan_path: 'docs/plans/judged.md',
            project: 'proj',
            checkout: 'main',
            status: 'done',
            phase: 'done',
            blue_id: 'blue-judged',
          },
          {
            id: 'e2',
            plan_path: 'docs/plans/landed.md',
            project: 'proj',
            checkout: 'main',
            status: 'done',
            phase: 'done',
            blue_id: 'blue-landed',
            merged: true,
          },
        ],
      },
    ],
  })

  const drawer = await openPlansDrawer(page)
  await drawer.getByRole('button', { name: /^Queues/ }).click()
  // The judged entry still merges; the landed one reports merged.
  await expect(drawer.getByTitle(/^Merge to main/)).toHaveCount(1)
  await expect(drawer.getByTitle(MERGE_TIP)).toBeVisible()
})
