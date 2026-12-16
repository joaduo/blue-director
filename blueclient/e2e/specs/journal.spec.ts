import { test, expect } from '../fixtures'
import { api, openApp } from '../helpers'

/** The detailed stage view (blue-agent backend) is built only from
 * stored `journal` events. The e2e stack runs the echo backend, so
 * the view is forced by re-announcing the conversation as blue-agent,
 * then the journal frames of one turn are injected. */
test.describe('detailed view (journal events)', () => {
  test('shows the agent reply and the turn end once @fast', async ({
    page,
    bus,
  }) => {
    await openApp(page)
    // A throwaway conversation: injected journal events get stored
    // under the current ref.
    const { ref, title } = await api.newConversation(`e2e journal ${Date.now()}`)
    const blueId = `devin-e2e-${Date.now()}`
    bus.emit('conversation_changed', {
      ref,
      title,
      backend: 'blue-agent',
      blue_id: blueId,
      agent: 'devin',
    })
    await expect(page.getByText(blueId)).toBeVisible()

    const turnId = `e2e-jr-${Date.now()}`
    const reply = `journal reply ${turnId}`
    const ts = Date.now() / 1000
    const frames = [
      { seq: 1, ts, kind: 'user_message', data: { text: `journal ping ${turnId}` } },
      { seq: 2, ts, kind: 'message', data: { text: reply } },
      { seq: 3, ts, kind: 'turn_result', data: { stop_reason: 'end_turn' } },
    ]
    for (const frame of frames) {
      bus.emit('journal', {
        ref,
        frame,
        turn_id: turnId,
        source: 'web',
        source_kind: 'user',
      })
    }

    await expect(page.getByText(`journal ping ${turnId}`)).toBeVisible()
    await expect(page.getByText(reply, { exact: true })).toHaveCount(1)
    await expect(page.getByText(/^Turn end_turn/)).toBeVisible()

    // The same frames are what REST returns for catch-up.
    const res = await api.get<{ events: { frame?: { kind: string } }[] }>(
      '/conversations/current/events?kinds=journal'
    )
    expect(res.events.map((e) => e.frame?.kind)).toEqual([
      'user_message',
      'message',
      'turn_result',
    ])
  })
})
