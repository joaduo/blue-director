import type { BusEvent } from '../types'
import { authQuery, markAuthRequired } from './auth'

/** This tab's client identity — `bluehud-<id>`, announced in the WS
 * `hello` as `client: "other"` (a display peer, never a speaker or a
 * web presence). */
const busClientId = `bluehud-${crypto.randomUUID().slice(0, 8)}`

export interface EventsConn {
  disconnect: () => void
}

let clockOffsetMs = 0

/** Seconds since the event with this id was emitted, in server time. */
export function idAge(id: number): number {
  return (Date.now() - clockOffsetMs - Math.floor(id / 1000)) / 1000
}

/** Connect to the secretary's /events WebSocket (live events only —
 * nothing is replayed, see docs/reference/event-bus.md). The server sends
 * `hello_ack` first; we answer with `hello`. Reconnects with
 * exponential backoff. */
export function connectEvents(
  onEvent: (ev: BusEvent) => void,
  onState?: (connected: boolean) => void
): EventsConn {
  let ws: WebSocket | null = null
  let closed = false
  let retry = 0
  let timer: ReturnType<typeof setTimeout> | null = null

  function open() {
    const proto = location.protocol === 'https:' ? 'wss' : 'ws'
    ws = new WebSocket(
      `${proto}://${location.host}/agent/events${authQuery()}`
    )
    ws.onopen = () => {
      retry = 0
      ws?.send(
        JSON.stringify({
          type: 'hello',
          client: 'other',
          client_id: busClientId,
        })
      )
      onState?.(true)
    }
    ws.onmessage = (m) => {
      const ev = JSON.parse(m.data) as BusEvent
      if (ev.type === 'hello_ack' && typeof ev.server_time === 'number') {
        clockOffsetMs = Date.now() - ev.server_time
      }
      onEvent(ev)
    }
    ws.onclose = (ev) => {
      // 4401 = the AuthGate refused the handshake — surface the login form.
      if (ev.code === 4401) markAuthRequired()
      onState?.(false)
      if (!closed) {
        timer = setTimeout(open, Math.min(1000 * 2 ** retry++, 10000))
      }
    }
    ws.onerror = () => ws?.close()
  }

  open()
  return {
    disconnect() {
      closed = true
      if (timer) clearTimeout(timer)
      ws?.close()
    },
  }
}
