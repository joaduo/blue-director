/** The agent chat header's bell toggles the session's
 * secretary-notification flag — `POST /agents/sessions/{ref}/notify`.
 * `/agents/sessions*` are faked per test — the e2e stack runs no
 * blue-agent sidecar. */
import { test, expect } from '../fixtures'
import { openApp } from '../helpers'

const BLUE_ID = 'claude-alpha-0001'

function session() {
  return {
    dispatch_id: 'disp0001',
    blue_id: BLUE_ID,
    agent: 'claude',
    project: 'proj',
    name: 'alpha-work',
    title: null,
    plan_path: '/checkout/.plans/foo-plan.md',
    state: 'idle',
    pending_permission: false,
    usage: null,
    last_activity: 1794900000,
    done: true,
    created_at: 1794900000,
    model: 'opus',
    notify: true,
  }
}

test('chat header bell mutes and unmutes the secretary @fast', async ({
  page,
}) => {
  const posts: { notify: boolean }[] = []
  await page.route(
    (url) => url.pathname === '/agent/agents/sessions',
    (route) => route.fulfill({ json: { sessions: [session()] } })
  )
  await page.route(
    (url) => url.pathname.startsWith(`/agent/agents/sessions/${BLUE_ID}`),
    (route) => {
      const path = new URL(route.request().url()).pathname
      if (path.endsWith('/events')) {
        return route.fulfill({ json: { events: [] } })
      }
      if (path.endsWith('/notify')) {
        const body = route.request().postDataJSON() as {
          notify: boolean
        }
        posts.push(body)
        return route.fulfill({ json: body })
      }
      if (path === `/agent/agents/sessions/${BLUE_ID}`) {
        return route.fulfill({ json: session() })
      }
      return route.fallback()
    }
  )
  await openApp(page)
  await page.getByTitle(/^Agents —/).first().click()
  const row = page.locator('aside li', { hasText: 'foo plan' })
  await row.getByTitle(/agent chat/).click()
  // The chat docks as a column — the bell sits in the expanded header,
  // one click deep behind the slim bar.
  await page.getByTestId('agent-chat-headerbar').click()

  await page.getByTitle(/^Mute secretary notifications/).click()
  await expect.poll(() => posts).toEqual([{ notify: false }])
  const unmute = page.getByTitle(/^Unmute secretary notifications/)
  await expect(unmute).toBeVisible()

  await unmute.click()
  await expect.poll(() => posts).toEqual([
    { notify: false },
    { notify: true },
  ])
  await expect(
    page.getByTitle(/^Mute secretary notifications/)
  ).toBeVisible()
})
