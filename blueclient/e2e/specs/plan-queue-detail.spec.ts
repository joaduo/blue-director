/** Queued-plan detail column in the projects drawer: the back arrow
 * sits at the left of the header, the width is resizable and
 * persisted like the other drawer columns, and the plan body is
 * rendered markdown with a raw-source toggle — plus the
 * missing-file state. The projects tree and the queue-entry
 * endpoint are faked per test. */
import type { Page } from '@playwright/test'
import { test, expect } from '../fixtures'
import { openApp } from '../helpers'

const LANE_KEY = 'proj:main'

const QUEUE_ENTRY = {
  id: 'e-1',
  plan_path: 'docs/plans/conv-1/foo-plan.md',
  project: 'proj',
  checkout: 'main',
  status: 'pending',
  enqueued_at: '2026-01-01T00:00:00',
  phase: 'pending',
}

const CONTENT = ['# Foo plan', '', 'Some **bold** text.', '', '```python', 'def hello():', '    return 1', '```'].join(
  '\n'
)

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
      busy: false,
      sessions: [],
      queue: {
        key: LANE_KEY,
        project: 'proj',
        checkout: 'main',
        pending: 1,
        entries: [QUEUE_ENTRY],
      },
      claim: null,
      actions: { enabled: true },
      probed: true,
    },
  ],
  probed: true,
}

async function seed(page: Page, plan: unknown) {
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
        json: { key: LANE_KEY, entry: QUEUE_ENTRY, plan },
      })
  )
}

async function openDetail(page: Page) {
  await page.getByTitle(/^Projects —/).click()
  const drawer = page.locator('aside').first()
  await drawer.locator('li', { hasText: 'foo plan' }).click()
  return page.locator('aside').nth(1)
}

test.beforeEach(async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 800 })
})

test('queue plan detail: left back arrow, resizable, markdown toggle @fast', async ({
  page,
}) => {
  await seed(page, { path: QUEUE_ENTRY.plan_path, content: CONTENT })
  await openApp(page)
  const col = await openDetail(page)
  await expect(col).toBeVisible()

  // Back arrow at the left of the header, name beside it with the
  // full path in its tooltip; close stays on the right.
  const back = col.getByTitle(/^Back to the tree/)
  const name = col.locator('span[title="docs/plans/conv-1/foo-plan.md"]')
  await expect(back).toBeVisible()
  await expect(name).toHaveText('foo plan')
  const backBox = await back.boundingBox()
  const nameBox = await name.boundingBox()
  const closeBox = await col.getByTitle(/^Close \(Esc\)/).boundingBox()
  expect(backBox!.x).toBeLessThan(nameBox!.x)
  expect(nameBox!.x).toBeLessThan(closeBox!.x)

  // Default body: rendered markdown (highlighted code block).
  const rendered = col.getByTestId('plan-rendered')
  await expect(rendered.locator('h1')).toHaveText('Foo plan')
  await expect(rendered.locator('strong')).toHaveText('bold')
  await expect(
    rendered.locator('pre code.hljs.language-python .hljs-keyword').first()
  ).toHaveText('def')

  // Toggle → syntax-highlighted raw source, and back.
  await col.getByTitle(/^Show source/).click()
  const raw = col.getByTestId('plan-raw')
  await expect(raw).toContainText('# Foo plan')
  await expect(raw.locator('.hljs-section').first()).toContainText('Foo plan')
  await expect(col.getByTestId('plan-rendered')).toHaveCount(0)
  await col.getByTitle(/^Show rendered/).click()
  await expect(col.getByTestId('plan-rendered')).toBeVisible()

  // Resize handle: drag widens and persists under the column's key.
  const handle = col.getByTestId('drawer-resize-handle')
  const hbox = await handle.boundingBox()
  await page.mouse.move(hbox!.x + hbox!.width / 2, hbox!.y + 200)
  await page.mouse.down()
  await page.mouse.move(hbox!.x + hbox!.width / 2 + 60, hbox!.y + 200)
  await page.mouse.up()
  expect((await col.boundingBox())!.width).toBe(380)
  await expect
    .poll(async () =>
      page.evaluate(
        () =>
          JSON.parse(localStorage.getItem('blueclient.settings') || '{}')
            .drawerWidths?.queuePlanDetail
      )
    )
    .toBe(380)

  // Double-click resets to the default width and drops the key.
  await handle.dblclick()
  expect((await col.boundingBox())!.width).toBe(320)
  await expect
    .poll(async () =>
      page.evaluate(
        () =>
          'queuePlanDetail' in
          (JSON.parse(localStorage.getItem('blueclient.settings') || '{}')
            .drawerWidths ?? {})
      )
    )
    .toBe(false)
})

test('queue plan detail shows the missing-file state @fast', async ({
  page,
}) => {
  await seed(page, null)
  await openApp(page)
  const col = await openDetail(page)
  await expect(col.getByText('Plan file no longer exists.')).toBeVisible()
  // No content — no rendered/raw views and no toggle button.
  await expect(col.getByTestId('plan-rendered')).toHaveCount(0)
  await expect(col.getByTestId('plan-raw')).toHaveCount(0)
  await expect(col.getByTitle(/^Show source|^Show rendered/)).toHaveCount(0)
})
