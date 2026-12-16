import { test, expect } from '../fixtures'
import type { Page } from '@playwright/test'
import { api, openApp, activeConv } from '../helpers'

const openDrawer = (page: Page) =>
  page.getByTitle(/^Secretary — conversations, list, resume, rename/).click()

/** The drawer row of a conversation (rows show their ref). */
const row = (page: Page, ref: string) =>
  page.locator('li', { hasText: ref })

const currentRef = async () =>
  (await api.get<{ ref: string }>('/session')).ref

test.describe('conversation actions', () => {
  test('header button starts a new conversation @fast', async ({ page }) => {
    await openApp(page)
    const before = await currentRef()
    await openDrawer(page)
    await page.getByTitle(/^New conversation — start fresh/).click()
    await expect.poll(currentRef).not.toBe(before)
    const after = await currentRef()
    // Desktop keeps the drawer open on select — the new current
    // conversation shows without reopening.
    await expect(
      activeConv(page, after)
    ).toBeVisible()
  })

  test('renames show up at once, from here or another client', async ({
    page,
  }) => {
    await openApp(page)
    const { ref } = await api.newConversation('e2e rename me')
    await openDrawer(page)
    const current = activeConv(page, ref)
    await expect(current).toContainText('e2e rename me')

    // From this client: the inline rename.
    const r = row(page, ref)
    await r.hover()
    await r.getByTitle('Rename conversation').click()
    // The row swaps to an input (its ref text hides while editing).
    await page.locator('li input').fill('e2e renamed here')
    await page.keyboard.press('Enter')
    await expect(current).toContainText('e2e renamed here')

    // From another client (REST): conversation_titled updates the
    // active row without switching conversations.
    await api.post('/conversations/rename', {
      ref,
      title: 'e2e renamed elsewhere',
    })
    await expect(current).toContainText('e2e renamed elsewhere')
    await expect(r).toContainText('e2e renamed elsewhere')
    expect(await currentRef()).toBe(ref)
  })

  test('archiving hides a row, the archive view restores it @fast', async ({
    page,
  }) => {
    await openApp(page)
    const { ref } = await api.newConversation('e2e archive me')
    await openDrawer(page)
    const r = row(page, ref)
    await expect(r).toBeVisible()

    // From this client: one click, no confirm — it's reversible.
    await r.hover()
    await r.getByTitle(/^Archive conversation/).click()
    await expect(r).toHaveCount(0)

    // The archive view lists it with the unarchive (back) icon.
    await page
      .getByTitle(/^Archived conversations — show the archive/)
      .click()
    const archived = row(page, ref)
    await expect(archived).toBeVisible()

    // From another client (REST): conversation_archived refilters
    // this client's view live.
    await api.post('/conversations/archive', { ref, archived: false })
    await expect(archived).toHaveCount(0)

    // Back to the active list: the row is restored.
    await page.getByTitle(/^Back to the active conversations list/).click()
    await expect(row(page, ref)).toBeVisible()
  })

  test('empty archive view says so @fast', async ({ page }) => {
    // The specs share one secretary home — skip when an earlier run
    // left archived conversations behind.
    const list = await api.get<{ conversations: { ref: string }[] }>(
      '/conversations?recent=1&archived=only'
    )
    test.skip(
      list.conversations.length > 0,
      'archived conversations exist in the shared state'
    )
    await openApp(page)
    await openDrawer(page)
    await page
      .getByTitle(/^Archived conversations — show the archive/)
      .click()
    await expect(
      page.getByText('No archived conversations.')
    ).toBeVisible()
  })

  test('sort direction flips the list order @fast', async ({ page }) => {
    await openApp(page)
    await api.newConversation('e2e aaaa sort')
    await api.newConversation('e2e zzzz sort')
    await openDrawer(page)

    // Name + default direction sorts alphabetically.
    await page.getByTitle(/^Sort & group/).click()
    await page.getByTitle(/^Alphabetical by conversation title/).click()
    const titles = () =>
      page.locator('li.group span.truncate').allTextContents()
    await expect
      .poll(async () => (await titles()).indexOf('e2e aaaa sort'))
      .toBeGreaterThanOrEqual(0)
    let order = await titles()
    expect(order.indexOf('e2e aaaa sort')).toBeLessThan(
      order.indexOf('e2e zzzz sort')
    )

    // The direction entry flips the order and reports the new one —
    // toggles keep the menu open, so the label change is visible.
    await page.getByTitle(/^Sort & group/).click()
    const dirButton = page.getByTitle(/^Flip the sort direction/)
    await expect(dirButton).toContainText('Ascending')
    await dirButton.click()
    await expect(dirButton).toContainText('Descending')
    order = await titles()
    expect(order.indexOf('e2e zzzz sort')).toBeLessThan(
      order.indexOf('e2e aaaa sort')
    )
  })

  test('deleting the current conversation lands on the next one', async ({
    page,
  }) => {
    await openApp(page)
    const { ref: previous } = await api.newConversation('e2e keep me')
    const { ref: doomed } = await api.newConversation('e2e delete me')
    await openDrawer(page)
    await expect(
      activeConv(page, doomed)
    ).toBeVisible()

    // Two-step inline confirm on the active row: the first click arms
    // the button (red icon + `?` badge), the second executes.
    const r = row(page, doomed)
    await r.hover()
    await r.getByTitle(/^Delete conversation/).click()
    const armed = r.getByTitle(/^Confirm delete/)
    await expect(armed.locator('span')).toHaveText('?')
    await armed.click()

    await expect(
      activeConv(page, previous)
    ).toBeVisible()
    await expect(row(page, doomed)).toHaveCount(0)
    expect(await currentRef()).toBe(previous)
  })
})
