/** Leftover-process sweep reports land in the notifications drawer:
 * bus `agent_leftover_processes` → bell badge → row listing pid /
 * kind / port / cmd → two-step kill POSTs to
 * `/agents/processes/kill` (faked — the e2e stack's real sidecar
 * would just verify-report anyway, and route-faking asserts the
 * exact request body). */
import { test, expect } from '../fixtures'
import { openApp } from '../helpers'

test('leftover process report lists pids and kills on confirm @fast', async ({
  page,
  bus,
}) => {
  const kills: { pid: number }[][] = []
  await page.route(
    (url) => url.pathname === '/agent/agents/processes/kill',
    (route) => {
      const body = route.request().postDataJSON() as {
        project?: string
        processes: { pid: number }[]
      }
      kills.push(body.processes)
      return route.fulfill({
        json: { results: [{ pid: 4321, status: 'killed' }] },
      })
    }
  )
  await openApp(page)
  bus.emit('agent_leftover_processes', {
    dispatch_id: 'disp0001',
    blue_id: 'devin-alpha-0001',
    agent: 'devin',
    project: 'proj',
    scope: 'agent',
    agent_user: 'agent-x',
    processes: [
      {
        pid: 4321,
        ppid: 1,
        user: 'agent-x',
        start: 'Mon Jan 1 10:00:00 2026',
        kind: 'vite',
        ports: [5173],
        cmd: 'vite --port 5173',
      },
    ],
  })
  // Unread badge on the rail bell.
  const bell = page.getByTitle(/^Notifications —/)
  await expect(bell.locator('span.rounded-full')).toHaveText('1')
  await bell.click()
  const drawer = page.locator('aside').first()
  await expect(drawer).toContainText(
    'devin-alpha-0001 left 1 leftover process'
  )
  await expect(drawer).toContainText('4321')
  await expect(drawer).toContainText('vite')
  await expect(drawer).toContainText(':5173')
  // Two-step kill — first click arms, the confirm click executes.
  await page.getByTitle(/^Kill leftover processes/).click()
  await page.getByTitle(/^Confirm kill/).click()
  await expect(drawer).toContainText('killed')
  expect(kills).toHaveLength(1)
  expect(kills[0][0].pid).toBe(4321)
})

test('drawer opens empty and dismisses rows @fast', async ({ page, bus }) => {
  await openApp(page)
  const bell = page.getByTitle(/^Notifications —/)
  await bell.click()
  const drawer = page.locator('aside').first()
  await expect(drawer).toContainText('No notifications yet.')
  bus.emit('agent_leftover_processes', {
    blue_id: 'devin-beta-0002',
    agent: 'devin',
    project: 'proj',
    scope: 'user',
    agent_user: 'agent-x',
    processes: [
      {
        pid: 777,
        start: 'Mon Jan 1 10:00:00 2026',
        kind: 'npm',
        ports: [3000],
        cmd: 'npm run dev',
        user: 'agent-x',
      },
    ],
  })
  await expect(drawer).toContainText('devin-beta-0002 left 1 leftover process')
  // A row arriving while the drawer is open doesn't re-badge.
  await expect(bell.locator('span.rounded-full')).toHaveCount(0)
  await page.getByTitle(/^Dismiss notification/).click()
  await expect(drawer).toContainText('No notifications yet.')
})
