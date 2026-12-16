/** Test-side bus client — speaks the same WS protocol as the voice
 * server (docs/reference/event-bus.md): the server sends `hello_ack` first,
 * `hello` registers a peer identity, `emit` broadcasts arbitrary
 * events, `prompt` submits fire-and-forget turns (a voice peer may
 * submit on behalf of another client). Live events only. */
import WebSocket from 'ws'
import { agentWs } from './stack'

export interface BusEvent {
  id?: number
  type: string
  [k: string]: unknown
}

let journalSeq = 9000

export class Bus {
  private ws: WebSocket
  private queue: BusEvent[] = []
  private waiters: {
    type: string
    resolve: (e: BusEvent) => void
    reject: (e: Error) => void
  }[] = []

  private constructor(ws: WebSocket) {
    this.ws = ws
    ws.on('message', (d) => {
      const ev = JSON.parse(d.toString()) as BusEvent
      const i = this.waiters.findIndex((w) => w.type === ev.type)
      if (i >= 0) this.waiters.splice(i, 1)[0].resolve(ev)
      else this.queue.push(ev)
    })
  }

  /** Connect + hello. The socket replays nothing, so only events
   * emitted after this connection arrive. */
  static async connect(
    meta: { client?: string; client_id?: string } = {}
  ): Promise<Bus> {
    const ws = new WebSocket(`${agentWs}/events`)
    const bus = new Bus(ws)
    await new Promise<void>((resolve, reject) => {
      ws.once('open', resolve)
      ws.once('error', reject)
    })
    ws.send(
      JSON.stringify({
        type: 'hello',
        client: meta.client ?? 'other',
        client_id:
          meta.client_id ?? `e2e-${Math.random().toString(36).slice(2, 8)}`,
      })
    )
    await bus.next('hello_ack')
    return bus
  }

  send(msg: Record<string, unknown>) {
    this.ws.send(JSON.stringify(msg))
  }

  /** Broadcast an arbitrary event via the server's `emit` handler. A
   * `turn_end` also closes the injected turn's journal — the real
   * pipeline stores a `turn_result` frame, without which the stage's
   * agent state would sit at "running" forever. */
  emit(type: string, payload: Record<string, unknown> = {}) {
    this.send({ type: 'emit', event: { type, ...payload } })
    if (type === 'turn_end' && typeof payload.turn_id === 'string') {
      this.emit('journal', {
        turn_id: payload.turn_id,
        source: payload.source ?? 'e2e-bot',
        ...(payload.ref ? { ref: payload.ref } : {}),
        frame: {
          seq: journalSeq++,
          ts: Date.now() / 1000,
          kind: 'turn_result',
          data: {
            stop_reason: payload.interrupted ? 'cancelled' : 'end_turn',
          },
        },
      })
    }
  }

  /** A stored journal frame — the stage renders frames, not records,
   * so an injected `agent_message`/`user_message` record alone leaves
   * no bubble; emit the frame the real pipeline would have stored. */
  journal(
    turnId: string,
    kind: string,
    data: Record<string, unknown>,
    source = 'e2e-bot'
  ) {
    this.emit('journal', {
      turn_id: turnId,
      source,
      frame: {
        seq: journalSeq++,
        ts: Date.now() / 1000,
        kind,
        data,
      },
    })
  }

  /** Submit a turn like a real producer. `onBehalfOf` (a client_id)
   * is honored only when this client hello'd as `client: "voice"`;
   * `conversation` pins the prompt to that conversation's queue. */
  prompt(
    text: string,
    turnId: string,
    onBehalfOf?: string,
    conversation?: string
  ) {
    this.send({
      type: 'prompt',
      text,
      turn_id: turnId,
      ...(onBehalfOf ? { on_behalf_of: onBehalfOf } : {}),
      ...(conversation ? { conversation } : {}),
    })
  }

  /** Buffered events already received — all of them, or only `type`.
   * Unlike `next` this never waits: for absence assertions let the
   * window close first, then drain. */
  drain(type?: string): BusEvent[] {
    if (type === undefined) return this.queue.splice(0)
    const out = this.queue.filter((e) => e.type === type)
    this.queue = this.queue.filter((e) => e.type !== type)
    return out
  }

  /** Next event of `type` — drains the buffered queue first. */
  next(type: string, timeoutMs = 5000): Promise<BusEvent> {
    const i = this.queue.findIndex((e) => e.type === type)
    if (i >= 0) return Promise.resolve(this.queue.splice(i, 1)[0])
    return new Promise((resolve, reject) => {
      const timer = setTimeout(
        () => reject(new Error(`timed out waiting for "${type}"`)),
        timeoutMs
      )
      this.waiters.push({
        type,
        resolve: (e) => {
          clearTimeout(timer)
          resolve(e)
        },
        reject,
      })
    })
  }

  close() {
    this.ws.close()
  }
}
