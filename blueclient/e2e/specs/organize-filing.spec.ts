/** Project + tag filing on conversations and plan drafts. The e2e
 * stack's agent_config seeds `runner.projects_paths` with proj1/proj2,
 * so the organize/set-project REST surface runs real registry
 * validation; the drawers show chips, a "Group by project" sectioning
 * and chip filters. The row-level dispatch/enqueue requests are
 * intercepted at the HTTP edge — lane mechanics are covered by
 * plan-dispatch/queue specs. */
import type { Page } from '@playwright/test'
import { test, expect } from '../fixtures'
import { api, openApp } from '../helpers'

const openConvDrawer = (page: Page) =>
  page
    .getByTitle(/^Secretary — conversations, list, resume, rename/)
    .click()
const openPlansDrawer = (page: Page) =>
  page.getByTitle(/^Plan drafts — preview and dispatch/).click()

/** The drawer row of a conversation (rows show their ref). */
const row = (page: Page, ref: string) =>
  page.locator('aside').locator('li', { hasText: ref })

const projectChip = (scope: ReturnType<Page['locator']>, name: string) =>
  scope.getByTitle(new RegExp(`^Project ${name} — click to filter`))
const tagChip = (scope: ReturnType<Page['locator']>, tag: string) =>
  scope.getByTitle(new RegExp(`^Tag ${tag} — click to filter`))

/** The group's section header li inside the drawer. */
const section = (page: Page, label: string) =>
  page
    .locator('aside')
    .locator('li.uppercase', { hasText: label })
    .first()

/** The floating menus' click-away backdrop — toggles keep the sort
 * menu open, so it's the overlay click (not the trigger) that closes
 * it and releases the rows below. */
const dismissOverlay = (page: Page) =>
  page.locator('div.fixed.inset-0.z-40').click()

test.describe('conversation filing', () => {
  test('chips, filters, group-by-project and the organize popover @fast', async ({
    page,
  }) => {
    await openApp(page)
    const a = await api.newConversation('e2e filing a')
    const b = await api.newConversation('e2e filing b')
    await api.post('/conversations/organize', {
      ref: a.ref,
      projects: ['proj1'],
      tags: ['urgent'],
    })
    await api.post('/conversations/organize', {
      ref: b.ref,
      tags: ['later'],
    })

    // The REST surface files and filters — multi-name is an AND.
    const byProj = await api.get<{ conversations: { ref: string }[] }>(
      '/conversations?project=proj1'
    )
    expect(byProj.conversations.map((c) => c.ref)).toContain(a.ref)
    expect(byProj.conversations.map((c) => c.ref)).not.toContain(b.ref)
    const byBoth = await api.get<{ conversations: { ref: string }[] }>(
      '/conversations?project=proj1&tag=later'
    )
    expect(byBoth.conversations).toHaveLength(0)

    await openConvDrawer(page)
    const drawer = page.locator('aside').first()
    const ra = row(page, a.ref)
    await expect(projectChip(ra, 'proj1')).toBeVisible()
    await expect(tagChip(ra, 'urgent')).toBeVisible()
    await expect(tagChip(row(page, b.ref), 'later')).toBeVisible()

    // Click a project chip — the pill appears, the list narrows.
    await projectChip(ra, 'proj1').click()
    await expect(row(page, b.ref)).toHaveCount(0)
    await page.getByTitle('Clear the project filter').click()
    await expect(row(page, b.ref)).toHaveCount(1)

    // Tag chip filters the same way.
    await tagChip(row(page, b.ref), 'later').click()
    await expect(row(page, a.ref)).toHaveCount(0)
    await page.getByTitle('Clear the tag filter').click()
    await expect(row(page, a.ref)).toHaveCount(1)

    // Group by project — a proj1 section header plus "No project",
    // sorted last.
    await drawer.getByTitle(/^Sort & group/).click()
    await page.getByRole('button', { name: 'Group by project' }).click()
    // Toggles keep the menu open — the backdrop click closes it and
    // releases the rows below.
    await dismissOverlay(page)
    await expect(section(page, 'proj1')).toBeVisible()
    await expect(section(page, 'No project')).toBeVisible()

    // "New conversation here" on the proj1 header files from
    // creation — the new current conversation shows the chip.
    const before = (await api.get<{ ref: string }>('/session')).ref
    await section(page, 'proj1')
      .getByTitle(/^New conversation here — filed under proj1/)
      .click()
    let newRef = before
    await expect
      .poll(async () => {
        newRef = (await api.get<{ ref: string }>('/session')).ref
        return newRef
      })
      .not.toBe(before)
    await expect(projectChip(row(page, newRef), 'proj1')).toBeVisible()

    // The organize popover edits the filing from the row's context
    // menu — the saved tags/projects land as chips and persist
    // server-side.
    await row(page, newRef).click({ button: 'right' })
    await page.getByRole('button', { name: 'Organize…' }).click()
    const pop = page.getByTestId('organize-popover')
    await expect(pop).toBeVisible()
    await pop.getByPlaceholder('Project name…').fill('proj2')
    await page.keyboard.press('Enter')
    await pop.getByPlaceholder('Free-form tag…').fill('e2e-tag')
    await page.keyboard.press('Enter')
    await pop.getByTestId('organize-save').click()
    // Filed under both projects, the row repeats per section.
    await expect(
      projectChip(row(page, newRef), 'proj2').first()
    ).toBeVisible()
    await expect(
      tagChip(row(page, newRef), 'e2e-tag').first()
    ).toBeVisible()
    const after = await api.get<{ conversations: { ref: string }[] }>(
      '/conversations?project=proj2&tag=e2e-tag'
    )
    expect(after.conversations.map((c) => c.ref)).toContain(newRef)
  })

  test('unknown project names are rejected @fast', async ({ page }) => {
    await openApp(page)
    const { ref } = await api.newConversation('e2e filing reject')
    await expect(
      api.post('/conversations/organize', { ref, projects: ['nope'] })
    ).rejects.toThrow('400')
  })
})

test.describe('plan project association', () => {
  test('set-project groups, filters and arms the row actions @fast', async ({
    page,
  }) => {
    await openApp(page)
    // Real drafts via the tool surface — one associated, one loose.
    const draft = await api.post<{ path: string }>(
      '/tools/create_plan_draft',
      { title: 'e2e filed plan', body: 'body', project: 'proj1' }
    )
    const loose = await api.post<{ path: string }>(
      '/tools/create_plan_draft',
      { title: 'e2e loose plan', body: 'body' }
    )
    await api.post('/plans/set-project', {
      plan_path: loose.path,
      project: 'proj2',
    })
    // Unknown names get the structured 400.
    await expect(
      api.post('/plans/set-project', {
        plan_path: loose.path,
        project: 'nope',
      })
    ).rejects.toThrow('400')
    await api.post('/plans/set-project', {
      plan_path: loose.path,
      project: 'proj2',
    })

    await openPlansDrawer(page)
    const drawer = page.locator('aside').first()
    const filed = drawer.locator('li', { hasText: 'e2e-filed-plan.md' })
    const moved = drawer.locator('li', { hasText: 'e2e-loose-plan.md' })
    await expect(filed).toBeVisible()
    await expect(moved).toBeVisible()

    // Group by project — proj1 and proj2 sections instead of the
    // conversation group.
    await drawer.getByTitle(/^Sort & group/).click()
    await page.getByRole('button', { name: 'Group by project' }).click()
    // Toggles keep the menu open — the backdrop click closes it and
    // releases the rows below.
    await dismissOverlay(page)
    await expect(section(page, 'proj1')).toBeVisible()
    await expect(section(page, 'proj2')).toBeVisible()

    // The row chip narrows the list to its project.
    await projectChip(moved, 'proj2').click()
    await expect(filed).toHaveCount(0)
    await expect(moved).toHaveCount(1)
    await page.getByTitle('Clear the project filter').click()
    await expect(filed).toHaveCount(1)
  })

  test('the row dispatch button posts the associated project @fast', async ({
    page,
  }) => {
    await openApp(page)
    const draft = await api.post<{ path: string }>(
      '/tools/create_plan_draft',
      { title: 'e2e row dispatch', body: 'body', project: 'proj1' }
    )
    let dispatched: Record<string, unknown> | undefined
    await page.route(
      (url) => url.pathname === '/agent/dispatch',
      (route) => {
        dispatched = route.request().postDataJSON()
        return route.fulfill({
          json: { dispatch_id: 'd-e2e', blue_id: 'blue-e2e' },
        })
      }
    )

    await openPlansDrawer(page)
    const drawer = page.locator('aside').first()
    const r = drawer.locator('li', { hasText: 'e2e-row-dispatch.md' })
    // Two-step: arm, then confirm — the POST carries the association.
    await r.getByTitle(/^Dispatch now on proj1/).click()
    await r.getByTitle(/^Confirm dispatch/).click()
    await expect.poll(() => dispatched).toBeTruthy()
    expect(dispatched).toMatchObject({
      plan_path: draft.path,
      project: 'proj1',
    })
  })

  test('the row enqueue button queues onto the associated project @fast', async ({
    page,
  }) => {
    await openApp(page)
    const draft = await api.post<{ path: string }>(
      '/tools/create_plan_draft',
      { title: 'e2e row enqueue', body: 'body', project: 'proj2' }
    )
    let enqueued: Record<string, unknown> | undefined
    await page.route(
      (url) => url.pathname === '/agent/plan-queues',
      async (route) => {
        if (route.request().method() === 'POST') {
          enqueued = route.request().postDataJSON()
          return route.fulfill({
            json: { queued: true, key: 'proj2:main', position: 1 },
          })
        }
        return route.fulfill({ json: { queues: [] } })
      }
    )

    await openPlansDrawer(page)
    const drawer = page.locator('aside').first()
    const r = drawer.locator('li', { hasText: 'e2e-row-enqueue.md' })
    await r.getByTitle(/^Enqueue on proj2/).click()
    await expect.poll(() => enqueued).toBeTruthy()
    expect(enqueued).toMatchObject({
      plan_path: draft.path,
      project: 'proj2',
    })
  })
})
