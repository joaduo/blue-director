import { describe, expect, it } from 'vitest'
import { collapseDetailRuns, groupAgentFrames } from './agentItems'
import type { AgentFrame } from '../../types'

const fr = (seq: number, kind: string, data: Record<string, unknown> = {}, source?: string, eventId?: number): AgentFrame =>
  ({ seq, ts: seq * 10, kind, data, source, eventId })

describe('groupAgentFrames', () => {
  it('maps a plain user message to a user item', () => {
    const items = groupAgentFrames([fr(1, 'user_message', { text: 'hi' }, 'mac')])
    expect(items).toEqual([
      { t: 'user', key: 'u1', seq: 1, ts: 10, text: 'hi', source: 'mac' },
    ])
  })

  it('strips a trailing system note from the user text', () => {
    const items = groupAgentFrames([
      fr(1, 'user_message', { text: 'do it\n\n[System note: reminder]' }),
    ])
    expect(items[0]).toMatchObject({ t: 'user', text: 'do it' })
  })

  it('lifts mention data onto the user item', () => {
    const mentions = [
      { kind: 'file', project: 'demo', path: 'src/a.py' },
      { kind: 'file', project: 'demo', path: 'src/b.py', line_start: 3, line_end: 9 },
      { kind: 'plan', project: '#plans', path: 'todo.md' },
    ]
    const items = groupAgentFrames([
      fr(1, 'user_message', {
        text: 'see these\n\n[System note: file mentions\n@src/a.py\n@src/b.py:3-9\n@#todo.md]',
        mentions,
      }),
    ])
    expect(items[0]).toMatchObject({ t: 'user', text: 'see these', mentions })
  })

  it('mention-less frames get no mentions value', () => {
    const items = groupAgentFrames([
      fr(1, 'user_message', { text: 'plain' }),
    ])
    expect(items[0].t === 'user' && items[0].mentions).toBeUndefined()
  })

  it('collapses the resume primer to a marker and keeps the real text', () => {
    const text =
      '[System note: this conversation continues after a reset. ' +
      'The transcript so far follows. Reply only to what follows.]\n' +
      'the actual ask'
    const items = groupAgentFrames([fr(7, 'user_message', { text })])
    expect(items).toHaveLength(2)
    expect(items[0]).toMatchObject({ t: 'system', text: 'context transcript primed', tone: 'muted' })
    expect(items[1]).toMatchObject({ t: 'user', text: 'the actual ask' })
  })

  it('swallows the bare __QUIET__ sentinel, flags a quiet message', () => {
    expect(groupAgentFrames([fr(1, 'message', { text: '__QUIET__' })])).toEqual([])
    const items = groupAgentFrames([fr(2, 'message', { text: '__QUIET__ standby' })])
    expect(items[0]).toMatchObject({ t: 'assistant', text: 'standby', quiet: true })
    const wait = groupAgentFrames([fr(3, 'message', { text: '__WAIT_ON__ x' })])
    expect(wait[0]).toMatchObject({ t: 'assistant', quiet: true })
  })

  it('pairs a tool_result with its call; an orphan result renders alone', () => {
    const items = groupAgentFrames([
      fr(1, 'tool_call', { tool_call_id: 'c1', name: 'read' }),
      fr(2, 'tool_result', { tool_call_id: 'c1', content: 'file body' }),
      fr(3, 'tool_result', { tool_call_id: 'orphan', content: 'lost', is_error: true }),
    ])
    expect(items).toHaveLength(2)
    expect(items[0]).toMatchObject({
      t: 'tool', name: 'read', content: 'file body', pending: false, isError: false,
    })
    expect(items[1]).toMatchObject({
      t: 'tool', name: 'tool_result', content: 'lost', isError: true, pending: false,
    })
  })

  it('marks an unanswered tool_call pending', () => {
    const items = groupAgentFrames([fr(1, 'tool_call', { tool_call_id: 'c9', name: 'exec' })])
    expect(items[0]).toMatchObject({ t: 'tool', name: 'exec', pending: true })
  })

  it('formats turn_result / error / interrupted as terminal system rows', () => {
    const items = groupAgentFrames([
      fr(1, 'turn_result', { stop_reason: 'end_turn', duration_ms: 2500, usage_norm: { total_tokens: 572 } }),
      fr(2, 'error', { message: 'boom' }),
      fr(3, 'interrupted', {}),
    ])
    expect(items[0]).toMatchObject({ t: 'system', text: 'Turn end_turn · 3s · 572 tok', tone: 'muted', terminal: true })
    expect(items[1]).toMatchObject({ t: 'system', text: 'Error: boom', tone: 'error', terminal: true })
    expect(items[2]).toMatchObject({ t: 'system', text: 'Turn interrupted', tone: 'warn', terminal: true })
  })

  it('permission_request carries the P work-letter; resolved is muted', () => {
    const items = groupAgentFrames([
      fr(1, 'permission_request', { tool_name: 'exec', description: 'run it' }),
      fr(2, 'permission_resolved', { decision: 'approved' }),
    ])
    expect(items[0]).toMatchObject({ t: 'system', tone: 'warn', letter: 'P' })
    expect(items[1]).toMatchObject({ t: 'system', text: 'Permission approved', tone: 'muted' })
  })

  it('lifecycle maps rc/error to muted vs warn', () => {
    const ok = groupAgentFrames([fr(1, 'lifecycle', { phase: 'setup', step: 'deps', rc: 0 })])
    const bad = groupAgentFrames([fr(2, 'lifecycle', { phase: 'setup', step: 'deps', rc: 1, error: 'nope' })])
    expect(ok[0]).toMatchObject({ tone: 'muted', text: 'setup setup/deps' })
    expect(bad[0]).toMatchObject({ tone: 'warn', text: expect.stringContaining('nope') })
  })

  it('unknown kinds render a muted system fallback', () => {
    const items = groupAgentFrames([fr(1, 'mystery_kind', { a: 1 })])
    expect(items[0]).toMatchObject({
      t: 'system',
      tone: 'muted',
      text: expect.stringContaining('mystery_kind'),
    })
  })
})

describe('collapseDetailRuns', () => {
  it('folds a thought+tool run into one group item with letters', () => {
    const items = collapseDetailRuns(
      groupAgentFrames([
        fr(1, 'user_message', { text: 'go' }),
        fr(2, 'thought', { text: 'thinking' }),
        fr(3, 'tool_call', { tool_call_id: 'r', name: 'read' }),
        fr(4, 'turn_result', { stop_reason: 'end_turn' }),
      ])
    )
    expect(items.map((i) => i.t)).toEqual(['user', 'group', 'system'])
    const g = items[1]
    if (g.t !== 'group') throw new Error('expected group')
    expect(g.letters).toBe('TR')
    expect(g.items).toHaveLength(2)
  })

  it('passes bare system notes through inline (no thought/tool = no group)', () => {
    const items = collapseDetailRuns(
      groupAgentFrames([
        fr(1, 'permission_resolved', { decision: 'ok' }),
        fr(2, 'message', { text: 'done' }),
      ])
    )
    expect(items.map((i) => i.t)).toEqual(['system', 'assistant'])
  })

  it('keys rows by bus event id so a journal seq restart cannot collide', () => {
    // A conversation whose agent session rebound mid-history: the
    // second journal's seqs restart at 1 — same seqs, different
    // bus event ids. Seq-derived keys would merge the two runs into
    // one group key and eat each other's rows.
    const items = collapseDetailRuns(
      groupAgentFrames([
        fr(1, 'user_message', { text: 'first session' }, undefined, 100),
        fr(2, 'thought', { text: 'a' }, undefined, 101),
        fr(3, 'tool_call', { tool_call_id: 'c1', name: 'exec' }, undefined, 102),
        fr(4, 'message', { text: 'reply one' }, undefined, 103),
        fr(1, 'user_message', { text: 'second session' }, undefined, 200),
        fr(2, 'thought', { text: 'b' }, undefined, 201),
        fr(3, 'tool_call', { tool_call_id: 'c2', name: 'exec' }, undefined, 202),
        fr(4, 'message', { text: 'reply two' }, undefined, 203),
      ])
    )
    const keys = items.flatMap((i) => (i.t === 'group' ? i.items.map((m) => m.key) : [i.key]))
    expect(new Set(keys).size).toBe(keys.length)
    const groups = items.filter((i) => i.t === 'group')
    expect(groups).toHaveLength(2)
    expect(groups[0].key).not.toBe(groups[1].key)
    // Dialogue bubbles stay top-level between the two chips.
    expect(items.map((i) => i.t)).toEqual([
      'user', 'group', 'assistant', 'user', 'group', 'assistant',
    ])
  })
})
