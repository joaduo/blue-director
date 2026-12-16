import { test, expect } from '../fixtures'
import { api, interruptButton, openApp, send } from '../helpers'

/** Mid-turn conversation switching + per-conversation prompt queues
 * (docs/reference/event-bus.md §10). Long turns come from the echo backend's
 * `!sleep N` dev hook: the reply is the text after it, N seconds
 * later. */

const stamp = () => `e2e-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`

const drawerButton = (page: import('@playwright/test').Page) =>
  page.getByTitle(/^Secretary — conversations, list, resume, rename/)

test.describe('mid-turn switching', () => {
  test('switch away mid-turn, chat elsewhere, come back to the full reply', async ({
    page,
  }) => {
    // Own conversation, so earlier specs' messages stay out of the
    // way — the client opens straight on it.
    const first = (await api.newConversation(`e2e midturn ${stamp()}`)).ref
    await openApp(page)
    const long = `largo ${stamp()}`
    await send(page, `!sleep 4 ${long}`)
    await expect(interruptButton(page)).toBeVisible()

    // Switch from the drawer while the turn is still running.
    await drawerButton(page).click()
    await page.getByTitle(/^New conversation — start fresh/).click()
    await expect
      .poll(async () => (await api.get<{ ref: string }>('/session')).ref)
      .not.toBe(first)
    const second = (await api.get<{ ref: string }>('/session')).ref
    // …and wait for THIS client to show it: a prompt is pinned to the
    // conversation on screen, so sending earlier would queue it in A.
    await expect(
      page.getByText(`!sleep 4 ${long}`, { exact: true })
    ).toHaveCount(0)
    await expect(page.getByText('No messages yet')).toBeVisible()

    // The new conversation is free: a message there gets its own
    // reply right away, untouched by the old turn's stream.
    const here = `aqui ${stamp()}`
    await send(page, here)
    await expect(page.getByText(here, { exact: true })).toHaveCount(2)
    await expect(page.getByText(long, { exact: true })).toHaveCount(0)

    // The background turn finishing is announced, not rendered here.
    await expect(page.getByText(/^Reply ready in/)).toBeVisible({
      timeout: 10_000,
    })
    await expect(page.getByText(long, { exact: true })).toHaveCount(0)

    // Back to the first conversation: the original turn is intact.
    // The drawer is still open on desktop (selecting keeps it open).
    await page.getByText(first, { exact: true }).click()
    await expect(page.getByText(long, { exact: true })).toHaveCount(1)
    await expect(page.getByText(`!sleep 4 ${long}`, { exact: true })).toHaveCount(1)
    await expect(page.getByText(here, { exact: true })).toHaveCount(0)

    // Server side: each reply is stored in its own conversation.
    const evs = (ref: string) =>
      api.get<{ events: { type: string; text?: string }[] }>(
        `/conversations/${encodeURIComponent(ref)}/events?kinds=agent_message`
      )
    const texts = async (ref: string) =>
      (await evs(ref)).events.map((e) => e.text)
    expect(await texts(first)).toContain(long)
    expect(await texts(first)).not.toContain(here)
    expect(await texts(second)).toEqual([here])
  })

  test('a message to a busy conversation waits in its queue', async ({
    page,
  }) => {
    await api.newConversation(`e2e queue ${stamp()}`)
    await openApp(page)
    const one = `uno ${stamp()}`
    const two = `dos ${stamp()}`
    await send(page, `!sleep 3 ${one}`)
    await expect(interruptButton(page)).toBeVisible()

    // Sent while the turn runs: shown as queued, not answered yet.
    await send(page, two)
    await expect(
      page.getByTitle(/^Queued — sent when the running turn/)
    ).toBeVisible()
    await expect(page.getByText(two, { exact: true })).toHaveCount(1)

    // The queued prompt fires only after the first reply lands.
    await expect(page.getByText(one, { exact: true })).toHaveCount(1, {
      timeout: 10_000,
    })
    await expect(page.getByText(two, { exact: true })).toHaveCount(2)
    await expect(
      page.getByTitle(/^Queued — sent when the running turn/)
    ).toHaveCount(0)

    const session = await api.get<{ ref: string }>('/session')
    const res = await api.get<{ events: { type: string; text?: string }[] }>(
      `/conversations/${encodeURIComponent(session.ref)}/events?kinds=user_message,agent_message`
    )
    const order = res.events
      .map((e) => `${e.type}:${e.text}`)
      .filter((t) => t.includes(one) || t.includes(two))
    expect(order).toEqual([
      `user_message:!sleep 3 ${one}`,
      `agent_message:${one}`,
      `user_message:${two}`,
      `agent_message:${two}`,
    ])
  })
})
