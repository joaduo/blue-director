import { test, expect } from '../fixtures'
import { api, openApp, activeConv } from '../helpers'

test.describe('conversation sync', () => {
  test('new and resume from a second client switch the chat', async ({
    page,
  }) => {
    await openApp(page)
    const session = await api.get<{ ref: string; conversation_version: number }>(
      '/session'
    )
    const first = session.ref

    // A second client creates a conversation over REST — the live
    // conversation_changed moves this client to it.
    const created = await api.newConversation('e2e second client')
    await page
      .getByTitle(/^Secretary — conversations, list, resume, rename/)
      .click()
    await expect(
      activeConv(page, created.ref)
    ).toBeVisible()
    await expect(page.getByText('e2e second client').first()).toBeVisible()

    // Resuming the first conversation over REST moves it back.
    await api.post('/conversations/resume', { ref: first })
    await expect(
      activeConv(page, first)
    ).toBeVisible()
  })

  // Coupled tabs only (the default): a pinned tab treats other refs
  // as background traffic — parallel-focus.spec.ts covers that side.
  test('a stored event for another ref triggers session revalidation', async ({
    page,
    bus,
  }) => {
    await openApp(page)
    // The switch was "missed": a stored event arrives for a ref we
    // don't show — the client revalidates against GET /session.
    const revalidation = page.waitForRequest('**/agent/session')
    bus.emit('user_message', {
      ref: '2099-01-01#999',
      turn_id: `e2e-stale-${Date.now()}`,
      source: 'e2e-bot',
      text: 'foreign ref event',
    })
    await revalidation
    // The foreign event is not rendered and the chat stays on the
    // server-current conversation.
    await expect(page.getByText('foreign ref event')).toHaveCount(0)
  })

  test('a foreign speech_assign ref also triggers revalidation', async ({
    page,
    bus,
  }) => {
    await openApp(page)
    const revalidation = page.waitForRequest('**/agent/session')
    bus.emit('speech_assign', {
      ref: '2099-01-01#999',
      turn_id: `e2e-stale-${Date.now()}`,
      target: 'voice-server',
      source: 'voice-server',
      source_kind: 'user',
    })
    await revalidation
  })
})
