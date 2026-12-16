/** The agent-finish "merge to main" offer — a successful finish leaves
 * a stored `merge_offer` record that renders an inline bubble in the
 * secretary chat (status resolved via `GET …/merge-status`, merge via
 * `POST …/merge`), and the agent chat carries an end-pinned merge card
 * with two-step confirm, dismiss and expiry. Sessions are faked over
 * REST — the e2e stack runs no blue-agent sidecar. */
import type { Page } from '@playwright/test'
import { test, expect } from '../fixtures'
import { openApp } from '../helpers'
import type { Bus } from '../bus'

const BLUE_ID = 'devin-merge-0001'

function session(lastActivity?: number) {
  return {
    dispatch_id: 'disp-m1',
    blue_id: BLUE_ID,
    agent: 'devin',
    project: 'proj',
    name: 'merge-work',
    title: null,
    plan_path: null,
    state: 'idle',
    pending_permission: false,
    usage: null,
    // Fresh by default: the merge card expires offers past the TTL.
    last_activity: lastActivity ?? Math.floor(Date.now() / 1000),
    done: true,
    created_at: Math.floor(Date.now() / 1000),
    checkout: '/checkouts/proj',
    checkout_name: 'main',
  }
}

const OFFER = {
  blue_id: BLUE_ID,
  dispatch_id: 'disp-m1',
  agent: 'devin',
  project: 'proj',
  checkout: '/checkouts/proj',
  checkout_name: 'main',
}

async function routeMerge(page: Page): Promise<() => boolean> {
  let called = false
  await page.route(
    (url) => url.pathname === `/agent/agents/sessions/${BLUE_ID}/merge`,
    (route) => {
      called = true
      route.fulfill({ json: { synced: true } })
    }
  )
  return () => called
}

function routeStatus(page: Page, status: string, detail?: string) {
  return page.route(
    (url) =>
      url.pathname === `/agent/agents/sessions/${BLUE_ID}/merge-status`,
    (route) => route.fulfill({ json: { status, detail: detail ?? null } })
  )
}

/** Stored merge_offer records accumulate in the shared conversation —
 * the bubble under test is always the latest one. */
const lastBubble = (page: Page) =>
  page.getByTestId('merge-offer-bubble').last()

/** Emit the offer and wait for ITS bubble to land — a bare `.last()`
 * would otherwise latch onto an earlier test's leftover record. */
async function emitOffer(page: Page, bus: Bus) {
  const before = await page.getByTestId('merge-offer-bubble').count()
  bus.emit('merge_offer', OFFER)
  await expect(page.getByTestId('merge-offer-bubble')).toHaveCount(
    before + 1
  )
}

function routeSessions(page: Page, s = session()) {
  return page.route(
    (url) => url.pathname === '/agent/agents/sessions',
    (route) => route.fulfill({ json: { sessions: [s] } })
  )
}

test('merge offer bubble posts the session merge @fast', async ({
  page,
  bus,
}) => {
  await routeSessions(page)
  await routeStatus(page, 'pending')
  const merged = await routeMerge(page)
  await openApp(page)

  // A successful finish's toast stays a plain notice — the stored
  // merge_offer record is the merge surface.
  bus.emit('agent_finished', {
    dispatch_id: 'disp-m1',
    blue_id: BLUE_ID,
    agent: 'devin',
    project: 'proj',
    state: 'idle',
    exit_kind: 'turn_result',
  })
  await emitOffer(page, bus)

  const bubble = lastBubble(page)
  await expect(bubble).toBeVisible()
  await expect(bubble).toContainText(`Agent ${BLUE_ID} finished`)

  // Two-step confirm like the agent card: first click only arms.
  await bubble.getByRole('button', { name: 'Merge to main' }).click()
  await expect(
    bubble.getByRole('button', { name: 'Confirm merge' })
  ).toBeVisible()
  expect(merged()).toBe(false)

  await Promise.all([
    page.waitForRequest(
      (r) =>
        r.method() === 'POST' &&
        r.url().includes(`/agents/sessions/${BLUE_ID}/merge`)
    ),
    bubble.getByRole('button', { name: 'Confirm merge' }).click(),
  ])
  await expect(bubble).toContainText('merged to main')
  await expect(bubble).toHaveAttribute('data-status', 'merged')
})

test('merge offer resolves its live status @fast', async ({
  page,
  bus,
}) => {
  await routeSessions(page)
  await routeStatus(page, 'gone', 'repository removed')
  await openApp(page)

  await emitOffer(page, bus)

  const bubble = lastBubble(page)
  await expect(bubble).toBeVisible()
  await expect(bubble).toContainText('merge no longer available')
  await expect(bubble).toContainText('repository removed')
  await expect(bubble).toHaveAttribute('data-status', 'gone')

  // The stored record replays on reload — status re-derives.
  await openApp(page)
  await expect(lastBubble(page)).toBeVisible()
})

test('merge offer refusal is retryable @fast', async ({ page, bus }) => {
  await routeSessions(page)
  await routeStatus(page, 'pending')
  await page.route(
    (url) => url.pathname === `/agent/agents/sessions/${BLUE_ID}/merge`,
    (route) =>
      route.fulfill({
        status: 409,
        json: { detail: { error: 'actions_disabled', reason: 'dirty' } },
      })
  )
  await openApp(page)

  await emitOffer(page, bus)

  const bubble = lastBubble(page)
  await bubble.getByRole('button', { name: 'Merge to main' }).click()
  await bubble.getByRole('button', { name: 'Confirm merge' }).click()
  await expect(bubble).toHaveAttribute('data-status', 'error')
  await expect(bubble.getByRole('button', { name: 'Retry' })).toBeVisible()
})

test('failed finish offers no merge @fast', async ({ page, bus }) => {
  await routeSessions(page)
  await openApp(page)
  const before = await page
    .getByTestId('merge-offer-bubble')
    .count()

  bus.emit('agent_finished', {
    dispatch_id: 'disp-m1',
    blue_id: BLUE_ID,
    agent: 'devin',
    project: 'proj',
    state: 'error',
    exit_kind: 'error',
  })

  await expect(page.getByText(`Agent ${BLUE_ID} failed`)).toBeVisible()
  await page.waitForTimeout(500)
  // No new bubble: failed finishes emit no merge_offer record.
  expect(
    await page.getByTestId('merge-offer-bubble').count()
  ).toBe(before)
})

async function openAgentChat(page: Page) {
  await page.getByTitle(/^Agents —/).first().click()
  await page
    .locator('aside li', { hasText: 'merge-work' })
    .getByTitle(/^Open agent chat/)
    .click()
}

async function routeAgentChat(page: Page, s = session()) {
  await routeSessions(page, s)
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

test('agent chat merge card arms then merges @fast', async ({
  page,
}) => {
  await routeAgentChat(page)
  const merged = await routeMerge(page)
  await openApp(page)
  await openAgentChat(page)

  const card = page.getByTestId('agent-merge-card')
  await expect(card).toBeVisible()

  // Two-step confirm: the first click only arms the button.
  await card.getByRole('button', { name: 'Merge to main' }).click()
  await expect(
    card.getByRole('button', { name: 'Confirm merge' })
  ).toBeVisible()
  expect(merged()).toBe(false)

  await Promise.all([
    page.waitForRequest(
      (r) =>
        r.method() === 'POST' &&
        r.url().includes(`/agents/sessions/${BLUE_ID}/merge`)
    ),
    card.getByRole('button', { name: 'Confirm merge' }).click(),
  ])
  await expect(card).toContainText('merged to main')
})

test('agent chat merge card dismiss persists @fast', async ({
  page,
}) => {
  await routeAgentChat(page)
  await openApp(page)
  await openAgentChat(page)

  const card = page.getByTestId('agent-merge-card')
  await expect(card).toBeVisible()
  await card.getByTitle(/^Dismiss —/).click()
  await expect(card).toBeHidden()

  // Per-session dismiss persists in localStorage across reloads.
  await openApp(page)
  await openAgentChat(page)
  await expect(page.getByTestId('agent-merge-card')).toBeHidden()
})

test('agent chat merge card hides past expiry @fast', async ({
  page,
}) => {
  // A session inactive for far longer than the offer TTL — its card
  // does not linger.
  await routeAgentChat(page, session(1_700_000_000))
  await openApp(page)
  await openAgentChat(page)
  await expect(page.getByTestId('agent-merge-card')).toBeHidden()
})
