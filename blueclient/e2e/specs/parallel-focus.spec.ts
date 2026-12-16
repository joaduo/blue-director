/** Per-client conversation focus (docs/reference/event-bus.md §11): two Blue
 * Client tabs start coupled (following server current); one pins
 * itself to a conversation and keeps showing it while the other moves
 * server current elsewhere. Prompts in each render only on their own
 * tab; creation and deletion in the independent tab never move the
 * coupled one. Long turns come from the echo backend's `!sleep N`
 * hook (the reply is the text after it, N seconds later). */
import type { Page } from '@playwright/test'
import { test, expect } from '../fixtures'
import { activeConv, api, openApp, send } from '../helpers'
import { queuedText } from '../speech'

const stamp = () => `${Date.now()}-${Math.random().toString(36).slice(2, 6)}`

const drawerButton = (page: Page) =>
  page.getByTitle(/^Secretary — conversations, list, resume, rename/)
const focusToggle = (page: Page) => page.getByTestId('focus-toggle')
/** The stage header names the conversation shown, ref included. */
const header = (page: Page, ref: string) =>
  page.locator(`main header button[title*="(${ref})"]`)
const row = (page: Page, ref: string) =>
  page.locator('li.group', { hasText: ref })
const serverRef = async () => (await api.get<{ ref: string }>('/session')).ref
const clientIdOf = (page: Page) =>
  page.evaluate(() => sessionStorage.getItem('blueclient.busClientId'))

test.describe('parallel conversations, per-client focus', () => {
  test('an independent tab stays on its conversation while a coupled one switches', async ({
    page,
    context,
    bus,
  }) => {
    const s = stamp()
    const b = await api.newConversation(`e2e pf B ${s}`)
    const a = await api.newConversation(`e2e pf A ${s}`) // server current
    const other = await context.newPage()
    await openApp(page)
    await openApp(other)

    // Both coupled, both on A; distinct per-tab identities.
    await expect(header(page, a.ref)).toBeVisible()
    await expect(header(other, a.ref)).toBeVisible()
    await expect(focusToggle(page)).toHaveAttribute('aria-pressed', 'false')
    await expect(focusToggle(page)).toHaveAttribute(
      'title',
      'Following server current — click to keep this conversation independent.'
    )
    const pageId = await clientIdOf(page)
    const otherId = await clientIdOf(other)
    expect(pageId).toMatch(/^webclient-/)
    expect(otherId).toMatch(/^webclient-/)
    expect(pageId).not.toBe(otherId)

    // The first tab decouples: pinned to A, the stage doesn't move.
    await focusToggle(page).click()
    await expect(focusToggle(page)).toHaveAttribute('aria-pressed', 'true')
    await expect(focusToggle(page)).toHaveAttribute(
      'title',
      'Independent — click to follow server current again.'
    )
    expect(
      await page.evaluate(() => sessionStorage.getItem('blueclient.conversationFocus'))
    ).toBe(a.ref)

    // The coupled tab switches server current to B from its drawer
    // (the global resume).
    await drawerButton(other).click()
    await other.getByText(b.ref, { exact: true }).click()
    await expect(header(other, b.ref)).toBeVisible()
    await expect.poll(serverRef).toBe(b.ref)

    // The pinned tab stays on A; its drawer tells "shown here" (A)
    // from server current (B).
    await drawerButton(page).click()
    await expect(activeConv(page, a.ref)).toBeVisible()
    await expect(
      row(page, b.ref).getByTestId('conv-server-current')
    ).toBeVisible()
    await expect(header(page, a.ref)).toBeVisible()

    // A prompt in each tab: each renders only its own conversation,
    // and the user turn in the pinned (non-current) A is assigned to
    // its submitter, not silenced.
    const alpha = `alpha-${s}`
    const beta = `beta-${s}`
    await send(page, `!sleep 3 ${alpha}`)
    const assignA = await (async () => {
      for (;;) {
        const ev = await bus.next('speech_assign', 8000)
        if (ev.ref === a.ref) return ev
      }
    })()
    expect(assignA.target).toBe(pageId)
    await send(other, `!sleep 3 ${beta}`)

    await expect(page.getByText(`!sleep 3 ${alpha}`, { exact: true })).toHaveCount(1)
    await expect(other.getByText(`!sleep 3 ${beta}`, { exact: true })).toHaveCount(1)
    // Both rows busy in the pinned tab's drawer at once.
    await expect(row(page, a.ref).getByTestId('conv-busy')).toBeVisible()
    await expect(row(page, b.ref).getByTestId('conv-busy')).toBeVisible()

    // Replies land on their own tab only.
    await expect(page.getByText(alpha, { exact: true })).toHaveCount(1, {
      timeout: 10_000,
    })
    await expect(other.getByText(beta, { exact: true })).toHaveCount(1, {
      timeout: 10_000,
    })
    await expect(page.getByText(beta)).toHaveCount(0)
    await expect(other.getByText(alpha)).toHaveCount(0)
    await expect(header(page, a.ref)).toBeVisible()
    await expect(header(other, b.ref)).toBeVisible()

    // Decoupled create: activate:false — the new conversation shows
    // here only; server current and the coupled tab stay on B.
    const created = page.waitForResponse(
      (r) => r.url().includes('/conversations/new') && r.request().method() === 'POST'
    )
    await page.getByTitle(/^New conversation — start fresh in this window only/).click()
    const res = await created
    expect(res.request().postDataJSON()).toMatchObject({ activate: false })
    const c = ((await res.json()) as { ref: string }).ref
    await expect(header(page, c)).toBeVisible()
    await expect(page.getByText('No messages yet')).toBeVisible()
    expect(await serverRef()).toBe(b.ref)
    await expect(header(other, b.ref)).toBeVisible()
    await expect(header(other, c)).toHaveCount(0)

    // A reload keeps the tab's id and pin (sessionStorage).
    await page.reload()
    await expect(header(page, c)).toBeVisible({ timeout: 15_000 })
    await expect(focusToggle(page)).toHaveAttribute('aria-pressed', 'true')
    expect(await clientIdOf(page)).toBe(pageId)

    // Deleting the focused conversation falls back to server current
    // (B) — still independent, with a toast.
    await drawerButton(page).click()
    const del = row(page, c).getByTitle(/^Delete conversation/)
    await row(page, c).hover()
    await del.click()
    await row(page, c).getByTitle(/^Confirm delete/).click()
    await expect(page.getByText(/was deleted — showing/)).toBeVisible()
    await expect(header(page, b.ref)).toBeVisible()
    await expect(focusToggle(page)).toHaveAttribute('aria-pressed', 'true')
    expect(
      await page.evaluate(() => sessionStorage.getItem('blueclient.conversationFocus'))
    ).toBe(b.ref)
    await expect(header(other, b.ref)).toBeVisible()

    // Coupling again follows server current: a REST switch moves both.
    await focusToggle(page).click()
    await expect(focusToggle(page)).toHaveAttribute('aria-pressed', 'false')
    await api.post('/conversations/resume', { ref: a.ref })
    await expect(header(page, a.ref)).toBeVisible()
    await expect(header(other, a.ref)).toBeVisible()
    await other.close()
  })

  test('the plans drawer lists the pinned conversation\'s drafts, not the server-current ones @fast', async ({
    page,
  }) => {
    const s = stamp()
    const a = await api.newConversation(`e2e pfp A ${s}`)
    const b = await api.newConversation(`e2e pfp B ${s}`) // server current
    const draft = (name: string) => ({
      path: `docs/plans/${name}`,
      name,
      modified: '2026-01-01T00:00:00',
      dispatch: null,
    })
    await page.route(
      (url) => url.pathname === '/agent/plans',
      (route) =>
        route.fulfill({
          json: {
            groups: [
              {
                key: 'g-a',
                label: 'group a',
                ref: a.ref,
                current: false,
                plans: [draft('g-a/pinned-draft.md')],
              },
              {
                key: 'g-b',
                label: 'group b',
                ref: b.ref,
                current: true,
                plans: [draft('g-b/server-draft.md')],
              },
            ],
          },
        })
    )

    await openApp(page)
    await expect(header(page, b.ref)).toBeVisible()
    // Move the coupled tab to A, then pin it there; server current can
    // move back to B without this tab following.
    await api.post('/conversations/resume', { ref: a.ref })
    await expect(header(page, a.ref)).toBeVisible()
    await focusToggle(page).click()
    await expect(focusToggle(page)).toHaveAttribute('aria-pressed', 'true')
    await api.post('/conversations/resume', { ref: b.ref })
    await expect.poll(serverRef).toBe(b.ref)
    await expect(header(page, a.ref)).toBeVisible()

    await page.getByTitle(/^Plan drafts — preview and dispatch/).click()
    const drawer = page.locator('aside').first()
    await expect(drawer.getByText('pinned-draft.md')).toBeVisible()
    await expect(drawer.getByText('server-draft.md')).toHaveCount(0)
  })

  test('decoupled, a foreign stored event is background traffic — no revalidation @fast', async ({
    page,
    bus,
  }) => {
    await openApp(page)
    await focusToggle(page).click()
    await expect(focusToggle(page)).toHaveAttribute('aria-pressed', 'true')
    let revalidated = false
    page.on('request', (r) => {
      if (r.url().endsWith('/agent/session')) revalidated = true
    })
    bus.emit('user_message', {
      ref: '2099-01-01#998',
      turn_id: `e2e-pf-foreign-${Date.now()}`,
      source: 'e2e-bot',
      text: 'pinned foreign ref event',
    })
    bus.emit('speech_assign', {
      ref: '2099-01-01#998',
      turn_id: `e2e-pf-foreign-assign-${Date.now()}`,
      target: 'voice-server',
      source: 'voice-server',
      source_kind: 'user',
    })
    await page.waitForTimeout(1000)
    expect(revalidated).toBe(false)
    await expect(page.getByText('pinned foreign ref event')).toHaveCount(0)
  })

  test('a user turn in the pinned, non-current conversation is spoken; the other one is not', async ({
    page,
    context,
    speech,
  }) => {
    void speech
    const s = stamp()
    const b = await api.newConversation(`e2e pfs B ${s}`)
    const a = await api.newConversation(`e2e pfs A ${s}`)
    await page.addInitScript(() => {
      localStorage.setItem(
        'blueclient.settings',
        JSON.stringify({ autoSpeak: true, voiceMode: false, handsFree: false, speakLastOnly: false })
      )
    })
    await openApp(page)
    await focusToggle(page).click()
    await expect(focusToggle(page)).toHaveAttribute('aria-pressed', 'true')
    // Server current moves to B; this tab stays pinned to A.
    await api.post('/conversations/resume', { ref: b.ref })
    const other = await context.newPage()
    await openApp(other)
    await expect(header(other, b.ref)).toBeVisible()
    await expect(header(page, a.ref)).toBeVisible()

    const mine = `Pinned reply ${s}.`
    await send(page, mine)
    await expect(page.getByText(mine, { exact: true })).toHaveCount(2)
    await expect.poll(() => queuedText(page)).toContain(mine)

    // A turn in B (on screen elsewhere) is neither rendered nor spoken here.
    const theirs = `Elsewhere reply ${s}.`
    await send(other, theirs)
    await expect(other.getByText(theirs, { exact: true })).toHaveCount(2)
    await page.waitForTimeout(500)
    expect(await queuedText(page)).not.toContain(theirs)
    await expect(page.getByText(theirs)).toHaveCount(0)
    await other.close()
  })
})
