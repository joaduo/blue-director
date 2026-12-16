import { test, expect } from '../fixtures'
import { api, openApp } from '../helpers'

test.describe('version badge @fast', () => {
  test('rail shows the running checkout version', async ({ page }) => {
    const v = await api.get<{
      sha: string
      branch: string
      date: string
      dirty?: boolean
    }>('/version')
    await openApp(page)
    const badge = page.getByTitle(/^Stack version/)
    await expect(badge).toContainText(v.sha.slice(0, 7))
    const title = await badge.getAttribute('title')
    expect(title).toContain(v.sha)
    expect(title).toContain(v.branch)
    expect(title).toContain(v.date)
  })
})
