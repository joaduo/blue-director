/** Search and discovery: drawer filters, the global search drawer
 * (default scopes + opt-in deep scan), the in-conversation find bar
 * and the plan-name hover preview. */
import { test, expect } from '../fixtures'
import { api, openApp, send } from '../helpers'

test.describe('search and discovery', () => {
  test('conversations drawer filters by title @fast', async ({
    page,
  }) => {
    await openApp(page)
    await api.newConversation('e2e filter target')
    await api.newConversation('e2e filter other')
    await page
      .getByTitle(/^Secretary — conversations, list, resume, rename/)
      .click()
    const drawer = page.locator('aside').first()
    await drawer.getByTitle(/^Search conversations/).click()
    await drawer
      .getByPlaceholder(/Filter by title or plan name/)
      .fill('target')
    await expect(
      drawer.locator('li', { hasText: 'e2e filter target' })
    ).toBeVisible()
    await expect(
      drawer.locator('li', { hasText: 'e2e filter other' })
    ).toBeHidden()
  })

  test('in-conversation find highlights and navigates matches @fast', async ({
    page,
  }) => {
    await openApp(page)
    await send(page, 'searchable banana text')
    // Echo backend: own bubble + the echoed reply.
    await expect(
      page.getByText('searchable banana text', { exact: true })
    ).toHaveCount(2)
    await page.getByTitle(/^Find in conversation/).click()
    const bar = page.getByPlaceholder('Find in conversation…')
    await bar.fill('banana')
    const marks = page.locator('main mark')
    await expect(marks).toHaveCount(2)
    await expect(page.getByText('1 of 2')).toBeVisible()
    await bar.press('Enter')
    await expect(page.getByText('2 of 2')).toBeVisible()
    await bar.press('Escape')
    await expect(bar).toBeHidden()
    await expect(marks).toHaveCount(0)
  })

  test('global search finds a conversation and deep-scans messages', async ({
    page,
  }) => {
    await openApp(page)
    const { ref } = await api.newConversation('e2e global needle')
    await send(page, 'deep-scan-haystack-42')
    await page
      .getByTitle(/^Search — plans, projects, conversations/)
      .click()
    const drawer = page.locator('aside').first()
    const box = drawer.getByPlaceholder(/Search plans, projects/)

    // Name scope: the conversation title matches.
    await box.fill('e2e global needle')
    const row = drawer.locator('li', { hasText: 'e2e global needle' })
    await expect(row).toBeVisible()
    await row.click()
    await expect(page.getByTitle(/^Conversation - /)).toContainText(
      'e2e global needle'
    )

    // Deep scope: only the opt-in "messages" scan greps bodies —
    // the name alone finds nothing for this needle.
    await box.fill('deep-scan-haystack-42')
    await expect(drawer.locator('li')).toHaveCount(0)
    await drawer.getByRole('button', { name: 'messages' }).click()
    const hit = drawer.locator('li', { hasText: ref })
    await expect(hit).toBeVisible({ timeout: 10_000 })
    await expect(hit).toContainText('deep-scan-haystack-42')
    // And the endpoint itself answers (server-side scan).
    const res = await api.get<{ results: unknown[] }>(
      '/search/conversations?q=deep-scan-haystack-42'
    )
    expect(res.results.length).toBeGreaterThan(0)
  })

  test('plan row hover shows the preview tooltip @fast', async ({
    page,
  }) => {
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
                  label: 'conv 1',
                  current: true,
                  ref: null,
                  plans: [
                    {
                      path: 'docs/plans/conv-1/foo-plan.md',
                      name: 'conv-1/foo-plan.md',
                      modified: '2026-01-01T00:00:00Z',
                      dispatch: null,
                    },
                  ],
                },
              ],
            },
          })
        if (url.pathname === '/agent/plans/conv-1/foo-plan.md')
          return route.fulfill({
            json: {
              name: 'conv-1/foo-plan.md',
              content: '# Foo plan\nstep one\nstep two',
            },
          })
        return route.fallback()
      }
    )
    await openApp(page)
    await page.getByTitle(/^Plan drafts — preview and dispatch/).click()
    const drawer = page.locator('aside').first()
    const name = drawer.locator('li', { hasText: 'foo-plan.md' })
    await expect(name).toBeVisible()
    await name.locator('span.truncate').hover()
    const tip = page.getByTestId('plan-hover-tip')
    await expect(tip).toBeVisible()
    await expect(tip).toContainText('step one')
    // Click still opens the plan detail column, unchanged.
    await name.click()
    await expect(
      page.locator('aside', { hasText: 'step two' })
    ).toBeVisible()
  })
})
