/** Drawers sit beside the chat stage (pushing it) instead of
 * overlaying it — the composer stays visible and clickable. */
import { test, expect } from '../fixtures'
import type { Locator, Page } from '@playwright/test'
import { api, busDot, composer, openApp, sendButton } from '../helpers'

const RAIL_DRAWERS = [
  ['conversations', /^Secretary —|^Back to secretary/],
  ['projects', /^Projects —/],
  ['plans', /^Plan drafts/],
  ['agents', /^Agents —/],
  ['settings', /^Settings —/],
] as const

test.describe('drawers push the chat', () => {
  test.beforeEach(async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 800 })
    await openApp(page)
  })

  for (const [name, tip] of RAIL_DRAWERS) {
    test(`${name} drawer leaves the composer visible and clickable @fast`, async ({ page }) => {
      const box = composer(page)
      const before = await box.boundingBox()
      await page.getByTitle(tip).first().click()
      const drawer = page.locator('aside').first()
      await expect(drawer).toBeVisible()
      const d = (await drawer.boundingBox())!
      const after = (await box.boundingBox())!
      // The chat stage shrank and the composer doesn't overlap the drawer.
      expect(after.width).toBeLessThan(before!.width)
      expect(after.x + after.width <= d.x || d.x + d.width <= after.x).toBe(true)
      // Nothing covers it: a real click lands and typing works.
      await box.click()
      await page.keyboard.type('still reachable')
      await expect(box).toHaveValue('still reachable')
      await expect(sendButton(page)).toBeVisible()
      await sendButton(page).click({ trial: true })
    })
  }

  test('selecting a conversation keeps the drawer open on desktop @fast', async ({
    page,
  }) => {
    // Click a non-current row — clicking the current one toggles its
    // plans chevron instead of selecting it.
    const { ref } = await api.get<{ ref: string }>('/session')
    await api.newConversation('e2e desktop hop')
    await page
      .getByTitle(/^Secretary — conversations, list, resume, rename/)
      .click()
    const drawer = page.locator('aside').first()
    await expect(drawer).toBeVisible()
    await drawer.locator('li', { hasText: ref }).first().click()
    // Desktop: the drawer stays open for hopping between items.
    await expect(drawer).toBeVisible()
    // It still closes on request — the rail toggle.
    await page
      .getByTitle(/^Secretary — conversations, list, resume, rename/)
      .click()
    await expect(drawer).toBeHidden()
  })

  test('selecting a conversation closes the drawer on mobile @fast', async ({
    page,
  }) => {
    await page.setViewportSize({ width: 500, height: 800 })
    // Click a non-current row — clicking the current one toggles its
    // plans chevron instead of selecting it.
    const { ref } = await api.get<{ ref: string }>('/session')
    await api.newConversation('e2e mobile hop')
    await page
      .getByTitle(/^Secretary — conversations, list, resume, rename/)
      .click()
    const drawer = page.locator('aside').first()
    await expect(drawer).toBeVisible()
    await drawer.locator('li', { hasText: ref }).first().click()
    await expect(drawer).toBeHidden()
  })
})

test.describe('mobile drawers overlay with a tap-to-close scrim', () => {
  test.use({ hasTouch: true })

  test.beforeEach(async ({ page }) => {
    await page.setViewportSize({ width: 500, height: 800 })
    await openApp(page)
  })

  /** What `elementFromPoint` reports at the composer center —
   * 'drawer'/'scrim' while covered, the hit element's tag once
   * nothing intercepts anymore. */
  const hitAtComposerCenter = (page: Page) =>
    composer(page)
      .boundingBox()
      .then((b) =>
        page.evaluate(
          ([x, y]) => {
            const el = document.elementFromPoint(x, y)
            if (!el) return 'none'
            if (el.closest('aside')) return 'drawer'
            if (el.closest('[data-testid="drawer-scrim"]'))
              return 'scrim'
            return el.tagName.toLowerCase()
          },
          [b!.x + b!.width / 2, b!.y + b!.height / 2]
        )
      )

  for (const [name, tip] of RAIL_DRAWERS) {
    test(`${name} drawer scrim-covers the stage, then frees the composer @fast`, async ({
      page,
    }) => {
      await page.getByTitle(tip).first().click()
      const drawer = page.locator('aside').first()
      await expect(drawer).toBeVisible()
      const scrim = page.getByTestId('drawer-scrim')
      await expect(scrim).toBeVisible()

      // The stage is covered — the composer center lands on the
      // drawer or its scrim, never on the textarea.
      expect(['drawer', 'scrim']).toContain(
        await hitAtComposerCenter(page)
      )

      await drawer.getByTitle('Close (Esc)').click()
      await expect(drawer).toBeHidden()
      await expect(scrim).toBeHidden()

      // No leftover layer intercepts: a real tap lands and typing works.
      const box = composer(page)
      await box.tap()
      await page.keyboard.type('back alive')
      await expect(box).toHaveValue('back alive')
      expect(await hitAtComposerCenter(page)).toBe('textarea')
    })
  }

  test('settings drawer survives android-tagged voices @fast', async ({
    page,
    speech,
  }) => {
    // Android `getVoices()` reports Java-locale tags (`es_US`,
    // `bs_BA_#Cyrl`) — `Intl.DisplayNames.of()` used to throw on
    // them inside the picker's computed, tearing down the drawer
    // and leaving the stage dead.
    await page.addInitScript(() => {
      const fake = (name: string, lang: string) =>
        ({
          name,
          lang,
          voiceURI: `fake:${name}`,
          default: false,
          localService: true,
        }) as SpeechSynthesisVoice
      const android = [
        fake('Google español', 'es_US'),
        fake('Google bosanski', 'bs_BA_#Cyrl'),
        fake('Google हिन्दी', 'hi_IN_#Deva'),
        fake('Google हिन्दी लैटिन', 'hi_IN_#Latn'),
        fake('Google US English', 'en_US'),
      ]
      const synth = window.speechSynthesis
      const real = synth.getVoices.bind(synth)
      synth.getVoices = () => [...real(), ...android]
    })
    await page.goto('/')
    await expect(busDot(page)).toHaveAttribute('title', /connected/, {
      timeout: 15_000,
    })

    await page.getByTitle(/^Settings —/).first().click()
    const drawer = page.locator('aside').first()
    await expect(drawer).toBeVisible()

    // Expanding groups the voices under per-language codes with
    // normalized tags and real language names — no crash, no dead stage.
    await drawer.getByTitle(/Change voices — expand/).click()
    await expect(drawer.getByText('bs-BA-Cyrl')).toBeVisible()
    await expect(drawer.getByText('es-US')).toBeVisible()
    // The only bs voice shows twice: the language's row, and the
    // Automatic row's auto-resolved name.
    await expect(drawer.getByText('Google bosanski')).toHaveCount(2)
    await expect(drawer.getByText('Automatic').first()).toBeVisible()
  })
})

test.describe('drawer resize + conversations ordering', () => {
  test.beforeEach(async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 800 })
    await openApp(page)
  })

  /** Ordered `li.group` conversation rows — nested plan branches
   * don't carry the class. */
  const convRows = (drawer: Locator) => drawer.locator('li.group')

  test('edge-drag resizes the drawer and persists across reload @fast', async ({
    page,
  }) => {
    await page
      .getByTitle(/^Secretary — conversations/)
      .first()
      .click()
    const drawer = page.locator('aside').first()
    await expect(drawer).toBeVisible()
    const before = (await drawer.boundingBox())!

    const handle = drawer.getByTestId('drawer-resize-handle')
    const hb = (await handle.boundingBox())!
    await page.mouse.move(hb.x + hb.width / 2, hb.y + 200)
    await page.mouse.down()
    await page.mouse.move(hb.x + hb.width / 2 + 100, hb.y + 200, {
      steps: 5,
    })
    await page.mouse.up()
    const grown = (await drawer.boundingBox())!
    expect(grown.width).toBeGreaterThan(before.width + 60)

    // Persisted in settings — a reload restores the same width.
    await openApp(page)
    await page
      .getByTitle(/^Secretary — conversations/)
      .first()
      .click()
    const again = page.locator('aside').first()
    await expect(again).toBeVisible()
    const persisted = (await again.boundingBox())!
    expect(Math.abs(persisted.width - grown.width)).toBeLessThan(2)

    // Double-click resets to the default w-80.
    await again.getByTestId('drawer-resize-handle').dblclick()
    const reset = (await again.boundingBox())!
    expect(Math.abs(reset.width - before.width)).toBeLessThan(2)
  })

  test('last-opened order is stable under background activity @fast', async ({
    page,
    bus,
  }) => {
    const { ref: first } = await api.get<{ ref: string }>('/session')
    const second = await api.newConversation('e2e stable order')
    // Back to the first conversation — it becomes most recently opened.
    await api.post('/conversations/resume', { ref: first })

    await page
      .getByTitle(/^Secretary — conversations/)
      .first()
      .click()
    const drawer = page.locator('aside').first()
    const rows = convRows(drawer)
    const order = () => rows.allTextContents()
    const pos = async (ref: string) =>
      (await order()).findIndex((t) => t.includes(ref))

    await expect
      .poll(async () => [await pos(first), await pos(second.ref)])
      .toEqual([0, expect.any(Number)])

    // A turn lands in the background conversation — the list
    // refreshes (its last_used_at bumps) but 'opened' order holds.
    await api.post(`/conversations/${encodeURIComponent(second.ref)}/prompt`, {
      text: 'e2e background ping',
      source: 'e2e',
    })
    await bus.next('turn_end', 10_000)
    await expect
      .poll(async () => [await pos(first), await pos(second.ref)])
      .toEqual([0, expect.any(Number)])

    // Under 'Last activity' the same refresh jumps it to the top —
    // the criterion is what was unstable, not the refresh itself.
    await page.getByTitle(/^Sort & group/).click()
    await page
      .getByRole('button', { name: 'Last activity', exact: true })
      .click()
    await expect
      .poll(async () => await pos(second.ref))
      .toBe(0)
  })

  test('group by plan status sections the list @fast', async ({ page }) => {
    const { ref: r1 } = await api.get<{ ref: string }>('/session')
    const c2 = await api.newConversation('e2e conv bravo')
    const c3 = await api.newConversation('e2e conv charlie')
    // c3 is current — most recently opened (a "no dispatches" conv).

    const dispatch = (id: string, done: boolean) => ({
      id,
      done,
      state: done ? 'done' : 'running',
      agent: 'devin',
      blue_id: `blue-${id}`,
    })
    const plan = (name: string, d: ReturnType<typeof dispatch> | null) => ({
      path: `docs/plans/${name}`,
      name,
      modified: '2026-01-01T00:00:00',
      dispatch: d,
    })
    await page.route(
      (url) => url.pathname === '/agent/plans',
      (route) =>
        route.fulfill({
          json: {
            groups: [
              {
                key: 'g-r1',
                label: 'g-r1',
                ref: r1,
                current: false,
                plans: [
                  plan('g-r1/p1.md', dispatch('d1', true)),
                  plan('g-r1/p2.md', null),
                ],
              },
              {
                key: 'g-c2',
                label: 'g-c2',
                ref: c2.ref,
                current: false,
                plans: [plan('g-c2/p3.md', dispatch('d2', false))],
              },
            ],
          },
        })
    )

    await page
      .getByTitle(/^Secretary — conversations/)
      .first()
      .click()
    const drawer = page.locator('aside').first()
    await page.getByTitle(/^Sort & group/).click()
    await page
      .getByRole('button', { name: 'Group by plan status', exact: true })
      .click()
    // Toggles don't close the menu — click the backdrop away.
    await page.locator('div.fixed.inset-0').click()

    // Sections order by the criterion's best member: c3 (just opened,
    // no plans) first, then all-dispatched (c2), then partial (r1).
    const headers = drawer.locator('li', {
      hasText: /dispatched|dispatches/,
    })
    await expect(headers).toHaveText([
      /No dispatches/,
      /All dispatched/,
      /Partially dispatched/,
    ])

    const y = async (loc: Locator) => (await loc.boundingBox())!.y
    const headerY = (name: RegExp) =>
      y(drawer.locator('li', { hasText: name }).first())
    const rowY = (ref: string) =>
      y(convRows(drawer).filter({ hasText: ref }).first())

    // Each row sits under its own section header.
    expect(await headerY(/No dispatches/)).toBeLessThan(await rowY(c3.ref))
    expect(await rowY(c3.ref)).toBeLessThan(await headerY(/All dispatched/))
    expect(await rowY(c2.ref)).toBeLessThan(
      await headerY(/Partially dispatched/)
    )
  })
})

/** `/agent/projects/overview` stub — the echo stack has no
 * agent_users config, so the real endpoint always answers empty. */
const overview = (c: Record<string, unknown>) => ({
  projects: [
    {
      name: 'alpha',
      path: '/tmp/alpha',
      agent_user: 'work',
      default_branch: 'main',
      checkouts: [
        {
          name: 'main',
          path: '/tmp/alpha',
          worktree: false,
          provisioned: true,
          branch: 'feat/queue',
          head: '0123456789abcdef0123456789abcdef01234567',
          dirty: false,
          files: 0,
          bytes: 0,
          busy: false,
          sessions: [],
          queue: null,
          claim: null,
          actions: { enabled: true },
          ...c,
        },
      ],
    },
  ],
})

type Payload = ReturnType<typeof overview>
const sse = (events: [string, unknown][]) =>
  events
    .map(([e, d]) => `event: ${e}\ndata: ${JSON.stringify(d)}\n\n`)
    .join('')
/** The skeleton tier of a payload — checkout shells, `probed: false`. */
const skeleton = (payload: Payload) => ({
  projects: payload.projects.map((p) => ({
    ...p,
    default_branch: undefined,
    probed: false,
    checkouts: p.checkouts.map((c) => ({
      name: c.name,
      path: c.path,
      worktree: c.worktree,
      queue: c.queue,
      claim: c.claim,
      probed: false,
    })),
  })),
})

/** Stub the progressive stream (skeleton → per-project detail →
 * done) and the one-shot overview with the same payload. */
const stubOverview = async (page: Page, payload: Payload) => {
  await page.route(
    (url) => url.pathname === '/agent/projects/overview/stream',
    (route) =>
      route.fulfill({
        contentType: 'text/event-stream',
        body: sse([
          ['skeleton', skeleton(payload)],
          ...payload.projects.map(
            (p) =>
              ['project', { project: { ...p, probed: true } }] as [
                string,
                unknown,
              ]
          ),
          ['done', {}],
        ]),
      })
  )
  await page.route(
    (url) => url.pathname === '/agent/projects/overview',
    (route) => route.fulfill({ json: payload })
  )
}

const openProjectsDrawer = async (page: Page) => {
  await page
    .getByTitle(/^Projects —/)
    .first()
    .click()
  return page.locator('aside').first()
}

test.describe('projects drawer checkout actions menu', () => {
  const openDrawer = openProjectsDrawer

  test.beforeEach(async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 800 })
    await openApp(page)
  })

  test('dirty checkout gates return-to-main, archive runs two-step @fast', async ({
    page,
  }) => {
    await stubOverview(
      page,
      overview({
        dirty: true,
        files: 3,
        actions: {
          enabled: false,
          reason:
            '3 uncommitted file(s) — archive or commit them first',
        },
      })
    )
    let archived = 0
    await page.route(
      (url) =>
        url.pathname ===
        '/agent/projects/alpha/checkouts/main/archive-dirty',
      (route) => {
        archived++
        return route.fulfill({
          json: { archive_branch: 'archive-dirty/feat-queue/1' },
        })
      }
    )

    await page
      .getByTitle(/^Projects —/)
      .first()
      .click()
    const drawer = page.locator('aside').first()
    await expect(
      drawer.getByText('dirty', { exact: true })
    ).toBeVisible()

    // The claim gate blocks return-to-main — the standalone icon
    // renders disabled with the reason in its tip.
    await expect(
      drawer.getByTitle(/^Return to main disabled — 3 uncommitted/)
    ).toBeVisible()
    // The ellipsis menu only exists on a dirty checkout, and 'archive
    // dirty' is its one action.
    await drawer.getByTitle(/^Checkout actions/).click()
    await expect(
      page.getByText(/dirty — 3 uncommitted file\(s\)/)
    ).toBeVisible()
    const archive = page.getByRole('button', {
      name: 'Archive dirty work',
      exact: true,
    })
    await expect(archive).toBeEnabled()

    // First click arms inside the menu; the second executes.
    await archive.click()
    const confirm = page.getByRole('button', {
      name: 'Confirm archive',
      exact: true,
    })
    await expect(confirm).toBeVisible()
    expect(archived).toBe(0)
    await confirm.click()
    expect(archived).toBe(1)
    await expect(confirm).toBeHidden()
    // The toast and the checkout row's status line both carry the
    // result — either proves it landed.
    await expect(
      page
        .getByText(/dirty work archived to archive-dirty\/feat-queue\/1/)
        .first()
    ).toBeVisible()
  })

  test('clean checkout hides the menu, return to main runs two-step @fast', async ({
    page,
  }) => {
    await stubOverview(page, overview({}))
    let cleaned = 0
    await page.route(
      (url) =>
        url.pathname === '/agent/projects/alpha/checkouts/main/cleanup',
      (route) => {
        cleaned++
        return route.fulfill({ json: { ok: true } })
      }
    )

    const drawer = await openDrawer(page)

    // No dirty state → the ellipsis menu isn't rendered at all; the
    // standalone icon carries the only checkout action.
    await expect(drawer.getByTitle(/^Checkout actions/)).toHaveCount(0)
    await drawer.getByTitle(/^Return to main —/).click()
    await expect(
      drawer.getByTitle(/^Confirm Return to main/)
    ).toBeVisible()
    expect(cleaned).toBe(0)
    await drawer.getByTitle(/^Confirm Return to main/).click()
    expect(cleaned).toBe(1)
    await expect(
      page.getByText(/returned to the default branch/).first()
    ).toBeVisible()
  })

  test('a running repo op closes the menu and reports on the row @fast', async ({
    page,
  }) => {
    await stubOverview(page, overview({ dirty: true, files: 1 }))
    // Hold the op's response until the spec releases it.
    let release!: () => void
    const gate = new Promise<void>((r) => (release = r))
    let archived = 0
    await page.route(
      (url) =>
        url.pathname ===
        '/agent/projects/alpha/checkouts/main/archive-dirty',
      async (route) => {
        archived++
        await gate
        return route.fulfill({
          json: { archive_branch: 'archive-dirty/feat-queue/1' },
        })
      }
    )

    const drawer = await openDrawer(page)
    await drawer.getByTitle(/^Checkout actions/).click()
    await page
      .getByRole('button', { name: 'Archive dirty work', exact: true })
      .click()
    await page
      .getByRole('button', { name: 'Confirm archive', exact: true })
      .click()

    // The menu closed on dispatch — nothing in it is actionable
    // while the op runs.
    await expect(
      page.getByRole('button', { name: 'Confirm archive', exact: true })
    ).toHaveCount(0)
    expect(archived).toBe(1)
    // The row reports the in-flight op and the ellipsis swapped to a
    // spinner whose tip explains the state (menu can't open).
    await expect(drawer.getByText('archiving…')).toBeVisible()
    await expect(drawer.getByTitle(/archiving…/)).toBeVisible()

    release()
    await expect(drawer.getByText('archiving…')).toHaveCount(0)
    await expect(
      page
        .getByText(/dirty work archived to archive-dirty\/feat-queue\/1/)
        .first()
    ).toBeVisible()
  })

  test('interrupted stream keeps skeleton rows, gates closed @fast', async ({
    page,
  }) => {
    // Skeleton arrives, then the stream dies before any probe lands.
    await page.route(
      (url) => url.pathname === '/agent/projects/overview/stream',
      (route) =>
        route.fulfill({
          contentType: 'text/event-stream',
          body: sse([['skeleton', skeleton(overview({}))]]),
        })
    )
    const drawer = await openDrawer(page)
    await expect(drawer.getByText('alpha', { exact: true })).toBeVisible()
    await expect(drawer.getByText('live state unavailable')).toBeVisible()
    await expect(drawer.getByTestId('probe-pending')).toHaveCount(0)
    await expect(page.getByText(/live probe interrupted/)).toBeVisible()
    // Return-to-main stays disabled while the probe never landed —
    // and a skeleton checkout reports no dirty state, so the
    // ellipsis menu never renders.
    await expect(
      drawer.getByTitle(/^Return to main disabled —/)
    ).toBeVisible()
    await expect(drawer.getByTitle(/^Checkout actions/)).toHaveCount(0)
  })

  test('older server without the stream falls back to one-shot @fast', async ({
    page,
  }) => {
    await page.route(
      (url) => url.pathname === '/agent/projects/overview/stream',
      (route) => route.fulfill({ status: 404, body: 'Not Found' })
    )
    await page.route(
      (url) => url.pathname === '/agent/projects/overview',
      (route) => route.fulfill({ json: overview({}) })
    )
    const drawer = await openDrawer(page)
    await expect(drawer.getByText('feat/queue')).toBeVisible()
  })
})

test.describe('projects drawer plan queue rows', () => {
  const entry = (
    id: string,
    plan: string,
    status: string,
    phase?: string
  ) => ({
    id,
    plan_path: `docs/plans/${plan}`,
    project: 'alpha',
    checkout: 'main',
    status,
    ...(phase ? { phase } : {}),
  })

  test.beforeEach(async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 800 })
    await openApp(page)
  })

  test('pending entries carry the circled queue badge, dispatched a dot @fast', async ({
    page,
  }) => {
    await stubOverview(
      page,
      overview({
        queue: {
          key: 'alpha:main',
          project: 'alpha',
          checkout: 'main',
          pending: 2,
          entries: [
            entry('e1', 'running.md', 'dispatched', 'running'),
            entry('e2', 'first.md', 'pending'),
            entry('e3', 'second.md', 'pending'),
          ],
        },
      })
    )

    const drawer = await openProjectsDrawer(page)
    // Multi-entry lane renders its "plan queue" header, then the rows.
    await expect(drawer.getByText('plan queue')).toBeVisible()
    // Waiting plans show the grey-ring ListOrdered badge with their
    // 1-based position and lane in the tip.
    await expect(
      drawer.getByTitle('Queued — position 1 on alpha · main', {
        exact: true,
      })
    ).toBeVisible()
    await expect(
      drawer.getByTitle('Queued — position 2 on alpha · main', {
        exact: true,
      })
    ).toBeVisible()
    // The dispatched head keeps the plain status dot — no badge.
    await expect(
      drawer.getByTitle('dispatched', { exact: true })
    ).toBeVisible()
    await expect(drawer.getByTitle(/^Queued — position/)).toHaveCount(2)
  })

  test('mergeable plan rows carry the two-step merge button @fast', async ({
    page,
  }) => {
    await stubOverview(
      page,
      overview({
        queue: {
          key: 'alpha:main',
          project: 'alpha',
          checkout: 'main',
          pending: 1,
          entries: [
            {
              ...entry('e1', 'running.md', 'dispatched', 'running'),
              blue_id: 'blue-e1',
            },
            {
              ...entry('e2', 'finished.md', 'dispatched'),
              blue_id: 'blue-e2',
            },
            {
              ...entry('e3', 'failed.md', 'dispatched', 'failed'),
              blue_id: 'blue-e3',
            },
            entry('e4', 'queued.md', 'pending'),
          ],
        },
        sessions: [
          {
            blue_id: 'blue-e1',
            agent: 'devin',
            name: 'running',
            state: 'running',
            plan_path: 'docs/plans/running.md',
          },
        ],
      })
    )
    let merged = 0
    await page.route(
      (url) => url.pathname === '/agent/agents/sessions/blue-e2/merge',
      (route) => {
        merged++
        return route.fulfill({ json: { state: 'merged' } })
      }
    )

    const drawer = await openProjectsDrawer(page)
    // Mergeable: dispatched entries with a blue_id and no merged
    // flag — pending and failed rows don't carry the button; a
    // still-running worker's tip says the last pushed head lands.
    await expect(
      drawer.getByTitle(/^Merge to main — merges the last pushed head/)
    ).toBeVisible()
    await expect(drawer.getByTitle(/^Merge to main/)).toHaveCount(2)
    // First click arms — nothing is dispatched yet.
    await drawer.getByTitle(/^Merge to main — lands this plan/).click()
    await expect(
      drawer.getByTitle(/^Confirm merge — lands the last pushed head/)
    ).toBeVisible()
    expect(merged).toBe(0)
    await drawer.getByTitle(/^Confirm merge/).click()
    expect(merged).toBe(1)
    await expect(
      page.getByText(/merged to the main repo/).first()
    ).toBeVisible()
  })
})
