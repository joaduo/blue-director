/** Decoupled-client conversation isolation (docs/reference/event-bus.md §11):
 * a pinned client's turn whose tool call creates or resumes a
 * conversation never moves the global one — the server answers with a
 * `focus_directive` naming only the requesting client. The echo
 * `!sleep N` hook holds the requester's turn open while the spec
 * plays the tool call over `/tools/*` — the same dispatch agent CLIs
 * use mid-turn. */
import type { Page } from '@playwright/test'
import { test, expect } from '../fixtures'
import { Bus } from '../bus'
import { api, openApp, send } from '../helpers'

const stamp = () => `${Date.now()}-${Math.random().toString(36).slice(2, 6)}`

const focusToggle = (page: Page) => page.getByTestId('focus-toggle')
const header = (page: Page, ref: string) =>
  page.locator(`main header button[title*="(${ref})"]`)
const serverRef = async () => (await api.get<{ ref: string }>('/session')).ref

test.describe('decoupled tool isolation', () => {
  test('a pinned client\'s tool switches stay off the global conversation', async () => {
    const s = stamp()
    const x = await api.newConversation(`e2e dci X ${s}`)
    const y = await api.newConversation(`e2e dci Y ${s}`) // server current

    const iso = await Bus.connect({ client: 'web', client_id: 'webclient-iso' })
    const cpl = await Bus.connect({ client: 'web', client_id: 'webclient-cpl' })
    try {
      iso.send({ type: 'focus', conversation: x.ref })

      // The natural-language ask: a held turn of the pinned client in X.
      iso.prompt('!sleep 8 hold', 'iso-t1', undefined, x.ref)
      const um = await iso.next('user_message')
      expect(um.ref).toBe(x.ref)

      // Mid-turn tool call (the agent CLI path), scoped to X.
      const created = await api.post<{ ref: string; note?: string }>(
        '/tools/new_conversation',
        { conv: x.ref, title: `e2e dci N ${s}` }
      )
      expect(created.note).toContain('requesting client')

      const dir = await iso.next('focus_directive')
      expect(dir.client_id).toBe('webclient-iso')
      expect(dir.ref).toBe(created.ref)
      expect(dir.title).toBe(`e2e dci N ${s}`)
      const createdEv = await iso.next('conversation_created')
      expect(createdEv.ref).toBe(created.ref)
      expect(createdEv.activate).toBe(false)
      expect(createdEv.from_ref).toBeUndefined()

      // The global conversation did not move: no conversation_changed
      // anywhere, no from_ref — nobody else reacts.
      expect(await serverRef()).toBe(y.ref)
      await new Promise((r) => setTimeout(r, 300))
      expect(iso.drain('conversation_changed')).toHaveLength(0)
      expect(cpl.drain('conversation_changed')).toHaveLength(0)
      // The directive is broadcast — but names only the requester.
      expect(cpl.drain('focus_directive')).toHaveLength(1)

      // Resume, isolated the same way: validated, directed — no
      // switch. Same held turn — a real agent turn calls its tools
      // sequentially too.
      const resumed = await api.post<{ ref: string }>(
        '/tools/resume_conversation',
        { conv: x.ref, ref: y.ref }
      )
      expect(resumed.ref).toBe(y.ref)
      const dir2 = await iso.next('focus_directive')
      expect(dir2.client_id).toBe('webclient-iso')
      expect(dir2.ref).toBe(y.ref)
      expect(await serverRef()).toBe(y.ref)
      await new Promise((r) => setTimeout(r, 300))
      expect(iso.drain('conversation_changed')).toHaveLength(0)
      expect(cpl.drain('conversation_changed')).toHaveLength(0)
    } finally {
      iso.close()
      cpl.close()
    }
  })

  test('a coupled client\'s tool switch still moves the global conversation', async () => {
    const s = stamp()
    const a = await api.newConversation(`e2e dcc A ${s}`) // server current
    const cpl = await Bus.connect({ client: 'web', client_id: 'webclient-cpl' })
    try {
      cpl.prompt('!sleep 8 hold', 'cpl-t1', undefined, a.ref)
      await cpl.next('user_message')
      const created = await api.post<{ ref: string }>(
        '/tools/new_conversation',
        { conv: a.ref, title: `e2e dcc N ${s}` }
      )
      const changed = await cpl.next('conversation_changed')
      expect(changed.ref).toBe(created.ref)
      expect(changed.from_ref).toBe(a.ref) // global path keeps from_ref
      expect(await serverRef()).toBe(created.ref)
      expect(cpl.drain('focus_directive')).toHaveLength(0)
    } finally {
      cpl.close()
    }
  })

  test('a decoupled tab re-pins on its own focus_directive', async ({
    page,
    bus,
  }) => {
    const s = stamp()
    const x = await api.newConversation(`e2e dtab X ${s}`)
    const y = await api.newConversation(`e2e dtab Y ${s}`)
    await openApp(page)
    await expect(header(page, y.ref)).toBeVisible()

    // Show X, pin the tab to it, then move the global one back to Y.
    await api.post('/conversations/resume', { ref: x.ref })
    await expect(header(page, x.ref)).toBeVisible()
    await focusToggle(page).click()
    await expect(focusToggle(page)).toHaveAttribute('aria-pressed', 'true')
    await api.post('/conversations/resume', { ref: y.ref })
    await expect(header(page, x.ref)).toBeVisible()

    // The user asks (in X) for a new conversation — the secretary's
    // tool runs isolated while the tab's turn is held open.
    await send(page, '!sleep 8 hold please')
    await bus.next('user_message') // the turn is in flight server-side
    const created = await api.post<{ ref: string }>(
      '/tools/new_conversation',
      { conv: x.ref, title: `e2e dtab N ${s}` }
    )

    // The tab re-pins to the new conversation — still decoupled — and
    // the global conversation never moved.
    await expect(header(page, created.ref)).toBeVisible()
    await expect(focusToggle(page)).toHaveAttribute('aria-pressed', 'true')
    expect(
      await page.evaluate(() =>
        sessionStorage.getItem('blueclient.conversationFocus')
      )
    ).toBe(created.ref)
    expect(await serverRef()).toBe(y.ref)
    await expect(page.getByText('No messages yet')).toBeVisible()
  })
})
