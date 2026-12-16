/** Following a tool-driven switch + the leader rule on re-coupling
 * (docs/reference/event-bus.md §11). The secretary's `new_conversation` tool is
 * driven over REST `/tools/*`, scoped to the conversation it "runs"
 * in (`conv`) — the same dispatch the agent backends use. */
import type { Page } from '@playwright/test'
import { test, expect } from '../fixtures'
import { api, openApp } from '../helpers'

const stamp = () => `${Date.now()}-${Math.random().toString(36).slice(2, 6)}`

const focusToggle = (page: Page) => page.getByTestId('focus-toggle')
const header = (page: Page, ref: string) =>
  page.locator(`main header button[title*="(${ref})"]`)
const serverRef = async () => (await api.get<{ ref: string }>('/session')).ref

async function decouple(page: Page) {
  await focusToggle(page).click()
  await expect(focusToggle(page)).toHaveAttribute('aria-pressed', 'true')
}

async function couple(page: Page) {
  await focusToggle(page).click()
  await expect(focusToggle(page)).toHaveAttribute('aria-pressed', 'false')
}

test.describe('follow a tool switch, lead on couple', () => {
  test('a tab pinned to the tool conversation follows the new one; coupled tabs too', async ({
    page,
    context,
  }) => {
    const s = stamp()
    const x = await api.newConversation(`e2e fl X ${s}`)
    const a = await api.newConversation(`e2e fl A ${s}`) // server current
    await openApp(page)
    await expect(header(page, a.ref)).toBeVisible()
    await decouple(page)
    // Server current moves away; this tab stays pinned on A.
    await api.post('/conversations/resume', { ref: x.ref })
    const other = await context.newPage()
    await openApp(other)
    await expect(header(other, x.ref)).toBeVisible()
    await expect(header(page, a.ref)).toBeVisible()

    // The secretary, talking in A, creates B.
    const b = await api.post<{ ref: string }>('/tools/new_conversation', {
      conv: a.ref,
      title: `e2e fl B ${s}`,
    })
    await expect.poll(serverRef).toBe(b.ref)
    // The pinned tab follows (still independent); the coupled one too.
    await expect(header(page, b.ref)).toBeVisible()
    await expect(focusToggle(page)).toHaveAttribute('aria-pressed', 'true')
    await expect(header(other, b.ref)).toBeVisible()

    // A tool switch from a conversation nobody pins moves only the
    // coupled tab.
    await api.post('/tools/resume_conversation', { conv: x.ref, ref: a.ref })
    await expect(header(other, a.ref)).toBeVisible()
    await expect(header(page, b.ref)).toBeVisible()
    await other.close()
  })

  test('the first tab to couple leads; the next one follows it', async ({
    page,
    context,
  }) => {
    const s = stamp()
    const b = await api.newConversation(`e2e lead B ${s}`)
    const a = await api.newConversation(`e2e lead A ${s}`) // server current
    await openApp(page)
    await expect(header(page, a.ref)).toBeVisible()
    await decouple(page) // tab 1 pinned on A
    await api.post('/conversations/resume', { ref: b.ref })
    const other = await context.newPage()
    await openApp(other)
    await expect(header(other, b.ref)).toBeVisible()
    await decouple(other) // tab 2 pinned on B — nobody coupled now

    // Tab 1 couples with no coupled follower around: it leads — the
    // global conversation becomes A and the tab doesn't jump.
    await couple(page)
    await expect.poll(serverRef).toBe(a.ref)
    await expect(header(page, a.ref)).toBeVisible()
    await expect(header(other, b.ref)).toBeVisible()

    // Tab 2 couples while tab 1 follows the global one: it jumps to A.
    await couple(other)
    await expect(header(other, a.ref)).toBeVisible()
    expect(await serverRef()).toBe(a.ref)
    await other.close()
  })
})
