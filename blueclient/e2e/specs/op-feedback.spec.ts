/** Operation feedback: a route-delayed delete asserts the whole
 * pending → settled lifecycle — the clicked button swaps to a
 * spinner, a `pending` toast sits top-center, the row's status line
 * runs amber → green, the success toast replaces the pending one,
 * and the outcome lands as an `op_result` entry in the
 * notifications drawer. The failure twin keeps the row and turns
 * everything red. Routine ops (resume/new/rename) are fully silent —
 * nothing while in flight, nothing on success; the visible switch is
 * the feedback. Their failures stay loud. */
import { test, expect } from '../fixtures'
import type { Page } from '@playwright/test'
import { api, openApp, activeConv } from '../helpers'

const openDrawer = (page: Page) =>
  page.getByTitle(/^Secretary — conversations, list, resume, rename/).click()

const row = (page: Page, ref: string) =>
  page.locator('li', { hasText: ref })

const toast = (page: Page, kind: string) =>
  page.locator(`[data-testid="toast"][data-kind="${kind}"]`)

const notificationsDrawer = (page: Page) => page.locator('aside').first()

test.describe('operation feedback', () => {
  test('deleting a conversation runs pending → success top-center @fast', async ({
    page,
  }) => {
    await openApp(page)
    const { ref } = await api.newConversation('e2e slow delete')

    // Hold the delete response until the in-flight state is asserted.
    let release!: () => void
    const gate = new Promise<void>((r) => (release = r))
    await page.route(
      (url) =>
        url.pathname === `/agent/conversations/${encodeURIComponent(ref)}`,
      async (route) => {
        await gate
        return route.continue()
      }
    )

    await openDrawer(page)
    const r = row(page, ref)
    await r.hover()
    await r.getByTitle(/^Delete conversation/).click()
    await r.getByTitle(/^Confirm delete/).click()

    // In-flight: the row's icon cluster is one spinner, the status
    // line is amber, and a pending toast is up top.
    await expect(r.locator('[data-testid="op-spinner"]')).toBeVisible()
    await expect(r.locator('[data-testid="op-status"]')).toHaveAttribute(
      'data-phase',
      'pending'
    )
    const pending = toast(page, 'pending')
    await expect(pending).toContainText('Deleting')
    const box = await pending.boundingBox()
    expect(box?.y ?? 999).toBeLessThan(100)

    release()

    // Settled: green toast where the pending one was, green row
    // status before the deferred exit drops the row.
    await expect(toast(page, 'success')).toContainText('Deleted')
    await expect(r.locator('[data-testid="op-status"]')).toHaveAttribute(
      'data-phase',
      'ok'
    )
    await expect(row(page, ref)).toHaveCount(0)

    // The outcome survives the toast — one op_result drawer entry.
    await page
      .getByTitle(/^Notifications — sweep reports and other notices/)
      .click()
    const drawer = notificationsDrawer(page)
    await expect(
      drawer.locator('li[data-type="op_result"]').first()
    ).toContainText('Delete conversation')
  })

  test('a failed delete turns the row red and stays @fast', async ({
    page,
  }) => {
    await openApp(page)
    const { ref } = await api.newConversation('e2e doomed delete')
    await page.route(
      (url) =>
        url.pathname === `/agent/conversations/${encodeURIComponent(ref)}`,
      (route) =>
        route.fulfill({
          status: 500,
          json: { error: 'e2e refuses deletes' },
        })
    )

    await openDrawer(page)
    const r = row(page, ref)
    await r.hover()
    await r.getByTitle(/^Delete conversation/).click()
    await r.getByTitle(/^Confirm delete/).click()

    // Error toast + red status on the still-listed row.
    await expect(toast(page, 'error')).toContainText('refuses deletes')
    const status = r.locator('[data-testid="op-status"]')
    await expect(status).toHaveAttribute('data-phase', 'error')
    await expect(status).toContainText('e2e refuses deletes')
    await expect(r).toBeVisible()

    // …and the failure lands in the drawer as an op_result entry.
    await page
      .getByTitle(/^Notifications — sweep reports and other notices/)
      .click()
    const drawer = notificationsDrawer(page)
    await expect(
      drawer.locator('li[data-type="op_result"]').first()
    ).toContainText('e2e refuses deletes')
  })

  test('resuming is quiet — nothing in flight, nothing on success @fast', async ({
    page,
  }) => {
    await openApp(page)
    const target = await api.newConversation('e2e quiet resume target')
    await api.newConversation('e2e quiet resume other')

    // Hold the resume response — the op is in flight while gated.
    let release!: () => void
    const gate = new Promise<void>((r) => (release = r))
    await page.route(
      (url) => url.pathname === '/agent/conversations/resume',
      async (route) => {
        await gate
        return route.continue()
      }
    )

    await openDrawer(page)
    const r = row(page, target.ref)
    // Waiting for the request guarantees the op is actually in
    // flight before asserting nothing renders for it.
    const sent = page.waitForRequest('/agent/conversations/resume')
    await r.click()
    await sent

    // In-flight: fully silent — no spinner, no amber status, no
    // pending toast.
    await expect(r.locator('[data-testid="op-spinner"]')).toHaveCount(0)
    await expect(r.locator('[data-testid="op-status"]')).toHaveCount(0)
    await expect(toast(page, 'pending')).toHaveCount(0)

    release()

    // Settled: the switch itself is the feedback — the row is
    // current and nothing fired: no toast, no status line.
    await expect(activeConv(page, target.ref)).toBeVisible()
    await expect(toast(page, 'pending')).toHaveCount(0)
    await expect(toast(page, 'success')).toHaveCount(0)
    await expect(r.locator('[data-testid="op-status"]')).toHaveCount(0)

    // …and no op_result entry landed in the notifications drawer.
    await page
      .getByTitle(/^Notifications — sweep reports and other notices/)
      .click()
    await expect(
      notificationsDrawer(page).locator('li[data-type="op_result"]')
    ).toHaveCount(0)
  })

  test('a failed resume still turns red and notifies @fast', async ({
    page,
  }) => {
    await openApp(page)
    const target = await api.newConversation('e2e doomed resume')
    await api.newConversation('e2e resume other')
    await page.route(
      (url) => url.pathname === '/agent/conversations/resume',
      (route) =>
        route.fulfill({
          status: 500,
          json: { error: 'e2e refuses resumes' },
        })
    )

    await openDrawer(page)
    const r = row(page, target.ref)
    await r.click()

    // Error toast + red status on the row — quiet only applies to
    // success.
    await expect(toast(page, 'error')).toContainText('refuses resumes')
    const status = r.locator('[data-testid="op-status"]')
    await expect(status).toHaveAttribute('data-phase', 'error')
    await expect(status).toContainText('e2e refuses resumes')

    // …and the failure still lands in the drawer.
    await page
      .getByTitle(/^Notifications — sweep reports and other notices/)
      .click()
    await expect(
      notificationsDrawer(page).locator('li[data-type="op_result"]').first()
    ).toContainText('e2e refuses resumes')
  })
})
