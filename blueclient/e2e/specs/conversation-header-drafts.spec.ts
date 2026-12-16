/** Secretary stage header (current conversation title + ref) and
 * per-conversation composer drafts persisted in localStorage. */
import type { Page } from '@playwright/test'
import { test, expect } from '../fixtures'
import { api, composer, openApp } from '../helpers'

const headerTitle = (page: Page) => page.getByTitle(/^Conversation - /)

test.describe('conversation header and drafts', () => {
  test('header shows the current title and follows switches @fast', async ({
    page,
  }) => {
    await openApp(page)
    const { ref } = await api.newConversation('e2e header one')
    await expect(headerTitle(page)).toContainText('e2e header one')
    await expect(headerTitle(page)).toContainText(ref)
    await api.post('/conversations/rename', { ref, title: 'e2e header two' })
    await expect(headerTitle(page)).toContainText('e2e header two')
  })

  test('each conversation keeps its own draft, across reloads', async ({
    page,
  }) => {
    await openApp(page)
    const a = await api.newConversation('e2e draft a')
    await expect(headerTitle(page)).toContainText('e2e draft a')
    await composer(page).fill('half-typed in A')

    const b = await api.newConversation('e2e draft b')
    await expect(headerTitle(page)).toContainText('e2e draft b')
    await expect(composer(page)).toHaveValue('')
    await composer(page).fill('typed in B')

    await api.post('/conversations/resume', { ref: a.ref })
    await expect(headerTitle(page)).toContainText('e2e draft a')
    await expect(composer(page)).toHaveValue('half-typed in A')

    await page.reload()
    await openApp(page)
    await expect(composer(page)).toHaveValue('half-typed in A')
    await api.post('/conversations/resume', { ref: b.ref })
    await expect(composer(page)).toHaveValue('typed in B')
  })
})
