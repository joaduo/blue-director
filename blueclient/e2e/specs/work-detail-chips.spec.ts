import { test, expect } from '../fixtures'
import { api, openApp } from '../helpers'
import type { Bus } from '../bus'
import type { Page } from '@playwright/test'

/** Collapsible work-detail chips: a run of thoughts/tool calls rides
 * a three-state cycle — collapsed, tail (last 5) while it is the live
 * tail, expanded — then folds into the letter chip once a bubble or a
 * turn-terminal row lands behind it. The echo backend stores injected
 * `journal` frames for the current conversation. */
test.describe('work detail chips', () => {
  /** Wire a fresh conversation to a fake agent session and return a
   * `frame()` helper that emits journal frames for it. */
  async function wireConversation(page: Page, bus: Bus, tag: string) {
    await openApp(page)
    const { ref, title } = await api.newConversation(
      `e2e chips ${tag} ${Date.now()}`
    )
    const blueId = `devin-e2e-${tag}-${Date.now()}`
    bus.emit('conversation_changed', {
      ref,
      title,
      backend: 'blue-agent',
      blue_id: blueId,
      agent: 'devin',
    })
    await expect(page.getByText(blueId)).toBeVisible()

    const turnId = `e2e-chip-${tag}-${Date.now()}`
    const t0 = Date.now() / 1000
    const frame = (
      seq: number,
      ts: number,
      kind: string,
      data: Record<string, unknown>
    ) =>
      bus.emit('journal', {
        ref,
        frame: { seq, ts, kind, data },
        turn_id: turnId,
        source: 'web',
      })
    return { frame, t0, turnId }
  }

  test('detail run folds into a chip behind a reply @fast', async ({
    page,
    bus,
  }) => {
    const { frame, t0, turnId } = await wireConversation(page, bus, 'fold')

    // The trailing run renders live (tail of ≤5 shows everything) —
    // tool row visible, no fold yet.
    frame(1, t0, 'user_message', { text: `chip ping ${turnId}` })
    frame(2, t0, 'thought', { text: 'thinking about chips' })
    frame(3, t0 + 42, 'tool_call', {
      tool_call_id: 'c1',
      name: 'exec',
      input: { command: 'ls' },
    })
    frame(4, t0 + 43, 'tool_result', {
      tool_call_id: 'c1',
      content: 'ok',
    })

    const toolRow = page.getByTitle(/^exec — click to expand/)
    const chip = page.getByTitle(/work details — .+ — click to/)
    await expect(toolRow).toBeVisible()

    // A reply bubble + the terminal row fold the run into the chip.
    frame(5, t0 + 50, 'message', { text: `chip reply ${turnId}` })
    frame(6, t0 + 51, 'turn_result', { stop_reason: 'end_turn' })

    await expect(page.getByText(`chip reply ${turnId}`)).toBeVisible()
    await expect(chip).toBeVisible()
    await expect(toolRow).toHaveCount(0)
    // T thought · C command; elapsed = tool ts − thought ts = 42s.
    await expect(chip).toContainText('TC')
    await expect(chip).toContainText('2 events')
    await expect(chip).toContainText('0:42')
    // Collapsed chevron: right-pointing, no rotation.
    await expect(chip.locator('svg').first()).not.toHaveClass(/rotate-/)

    // Cycle collapsed → tail → expanded → collapsed. With two members
    // tail already renders the whole run; the chevron tracks state.
    await chip.click()
    await expect(chip.locator('svg').first()).toHaveClass(/rotate-45/)
    await expect(toolRow).toBeVisible()
    await expect(
      page.getByTitle(/^Reasoning — \d+ chars$/)
    ).toBeVisible()

    await chip.click()
    await expect(chip.locator('svg').first()).toHaveClass(/rotate-90/)
    await expect(toolRow).toBeVisible()

    await chip.click()
    await expect(chip.locator('svg').first()).not.toHaveClass(/rotate-/)
    await expect(toolRow).toHaveCount(0)
  })

  test('a long streaming run tails at 5 entries @fast', async ({
    page,
    bus,
  }) => {
    const { frame, t0 } = await wireConversation(page, bus, 'tail')

    // Seven tool calls in a still-open run — the live tail caps the
    // visible members at the last 5 behind a "… N earlier" marker.
    frame(1, t0, 'user_message', { text: 'tail me' })
    let seq = 2
    for (let i = 1; i <= 7; i++) {
      frame(seq++, t0 + i, 'tool_call', {
        tool_call_id: `c${i}`,
        name: 'exec',
        input: { command: `cmd${i}` },
      })
      frame(seq++, t0 + i + 0.1, 'tool_result', {
        tool_call_id: `c${i}`,
        content: 'ok',
      })
    }

    const chip = page.getByTitle(/work details — .+ — click to/)
    const toolRows = page.getByTitle(/click to expand input\/output/)
    await expect(chip).toContainText('7 events')
    await expect(toolRows).toHaveCount(5)
    // Last five visible; the first two hide behind the marker.
    await expect(page.getByText('cmd7')).toBeVisible()
    await expect(page.getByText('cmd2')).toHaveCount(0)
    const marker = page.getByTitle(/earlier events hidden/)
    await expect(marker).toContainText('… 2 earlier')
    // Tail is the live default: the chevron sits at 45°.
    await expect(chip.locator('svg').first()).toHaveClass(/rotate-45/)

    // tail → expanded: every member renders, the marker goes away.
    await chip.click()
    await expect(chip.locator('svg').first()).toHaveClass(/rotate-90/)
    await expect(toolRows).toHaveCount(7)
    await expect(page.getByText('cmd1')).toBeVisible()
    await expect(marker).toHaveCount(0)

    // expanded → collapsed: chip only.
    await chip.click()
    await expect(toolRows).toHaveCount(0)
    await expect(page.getByText('cmd7')).toHaveCount(0)

    // collapsed → tail again: the marker returns.
    await chip.click()
    await expect(toolRows).toHaveCount(5)
    await expect(marker).toContainText('… 2 earlier')

    // The marker itself expands the whole run.
    await marker.click()
    await expect(toolRows).toHaveCount(7)
  })

  test('collapse overrides do not leak across conversations @fast', async ({
    page,
    bus,
  }) => {
    await openApp(page)
    // Same wiring as wireConversation but without re-opening the app —
    // the leak only shows on a live conversation switch (a reload
    // would reset the component anyway).
    const wire = async (tag: string) => {
      const { ref, title } = await api.newConversation(
        `e2e chips ${tag} ${Date.now()}`
      )
      const blueId = `devin-e2e-${tag}-${Date.now()}`
      const turnId = `e2e-chip-${tag}-${Date.now()}`
      const t0 = Date.now() / 1000
      bus.emit('conversation_changed', {
        ref,
        title,
        backend: 'blue-agent',
        blue_id: blueId,
        agent: 'devin',
      })
      await expect(page.getByText(blueId)).toBeVisible()
      const frame = (
        seq: number,
        ts: number,
        kind: string,
        data: Record<string, unknown>
      ) =>
        bus.emit('journal', {
          ref,
          frame: { seq, ts, kind, data },
          turn_id: turnId,
          source: 'web',
        })
      return { frame, t0, turnId }
    }
    // Identical seqs in both journals → identical group keys, the
    // collision the leak needs.
    const run = (w: { frame: (s: number, t: number, k: string, d: Record<string, unknown>) => void; t0: number; turnId: string }) => {
      w.frame(1, w.t0, 'user_message', { text: `ping ${w.turnId}` })
      w.frame(2, w.t0, 'thought', { text: 'thinking' })
      w.frame(3, w.t0 + 1, 'tool_call', {
        tool_call_id: 'c1',
        name: 'exec',
        input: { command: 'ls' },
      })
      w.frame(4, w.t0 + 2, 'tool_result', {
        tool_call_id: 'c1',
        content: 'ok',
      })
    }
    const toolRow = () => page.getByTitle(/^exec — click to expand/)
    const chip = () => page.getByTitle(/work details — .+ — click to/)

    const a = await wire('swA')
    run(a)
    await expect(toolRow()).toBeVisible()
    // tail → expanded → collapsed: leave an explicit collapsed
    // override on A's group while it is still the live tail.
    await chip().click()
    await chip().click()
    await expect(toolRow()).toHaveCount(0)

    const b = await wire('swB')
    run(b)
    // B's identical run rides its own live tail — A's collapsed
    // override (same seq-derived group key) must not hide it.
    await expect(toolRow()).toBeVisible()
    await expect(chip().locator('svg').first()).toHaveClass(/rotate-45/)
  })
})
