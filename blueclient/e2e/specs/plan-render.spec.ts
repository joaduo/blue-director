/** Plan detail column: rendered markdown by default, a raw
 * (highlighted) toggle, and the side-preview third column. Plan list
 * + content are faked per test. */
import type { Page } from '@playwright/test'
import { test, expect } from '../fixtures'
import { openApp } from '../helpers'

const CONTENT = [
  '# Foo plan',
  '',
  'Some **bold** text and `inline`.',
  '',
  '```python',
  'def hello():',
  '    return 1',
  '```',
  '',
  '<img src=x onerror="window.__xss=1">',
].join('\n')

async function seed(page: Page) {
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
      if (url.pathname === '/agent/plans/conv-1/foo-plan.md')
        return route.fulfill({
          json: { name: 'conv-1/foo-plan.md', content: CONTENT },
        })
      return route.fallback()
    }
  )
}

test('plan detail renders markdown, toggles raw, opens side preview @fast', async ({
  page,
}) => {
  await seed(page)
  await openApp(page)
  await page.getByTitle(/^Plan drafts — preview and dispatch/).click()
  await page.locator('aside').first().locator('li', { hasText: 'foo-plan.md' }).click()
  const col = page.locator('aside').nth(1)

  // Compact header: filename (full path in tooltip), no "Plan draft".
  await expect(col.getByTestId('plan-detail-name')).toHaveText('foo-plan.md')
  await expect(col.getByTestId('plan-detail-name')).toHaveAttribute(
    'title',
    'docs/plans/conv-1/foo-plan.md'
  )
  await expect(col.getByText('Plan draft', { exact: true })).toHaveCount(0)

  // Default: rendered, code block highlighted, HTML sanitized.
  const rendered = col.getByTestId('plan-rendered')
  await expect(rendered.locator('h1')).toHaveText('Foo plan')
  await expect(rendered.locator('strong')).toHaveText('bold')
  await expect(rendered.locator('pre code.hljs.language-python .hljs-keyword').first()).toHaveText('def')
  await expect(rendered.locator('img')).not.toHaveAttribute('onerror', /.*/)
  expect(await page.evaluate(() => (window as any).__xss)).toBeUndefined()

  // Toggle → raw, highlighted markdown source.
  await col.getByTitle(/^Show source/).click()
  const raw = col.getByTestId('plan-raw')
  await expect(raw).toContainText('# Foo plan')
  await expect(raw.locator('.hljs-section').first()).toContainText('Foo plan')
  await expect(col.getByTestId('plan-rendered')).toHaveCount(0)
  await col.getByTitle(/^Show rendered/).click()
  await expect(col.getByTestId('plan-rendered')).toBeVisible()

  // Side preview: third column renders, middle flips to raw.
  await col.getByTitle(/^Side preview/).click()
  const third = page.locator('aside').nth(2)
  await expect(third.getByTestId('plan-rendered').locator('h1')).toHaveText('Foo plan')
  await expect(col.getByTestId('plan-raw')).toBeVisible()

  // Esc closes right-to-left: render column first, then the detail.
  await page.keyboard.press('Escape')
  await expect(page.getByTestId('plan-rendered')).toHaveCount(0)
  await expect(col.getByTestId('plan-raw')).toBeVisible()
  await col.getByTitle(/^Side preview/).click()
  await expect(page.locator('aside')).toHaveCount(3)

  // Back arrow closes the detail and resets: reopening starts rendered.
  await col.getByTitle(/^Back to plans/).click()
  await expect(page.locator('aside')).toHaveCount(1)
  await page.locator('aside').first().locator('li', { hasText: 'foo-plan.md' }).click()
  await expect(page.locator('aside')).toHaveCount(2)
  await expect(page.locator('aside').nth(1).getByTestId('plan-rendered')).toBeVisible()
})
