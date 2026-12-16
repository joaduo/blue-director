import type { BusEvent } from '../types'
import { authQuery, markAuthRequired } from './auth'

const CLIENT_ID_KEY = 'blueclient.busClientId'

/** This tab's client identity — announced in the WS `hello`, stamped
 * by the secretary as the prompt source (`webclient-<id>`) and matched
 * against `speech_assign` targets. Kept in `sessionStorage`: a reload
 * keeps it (the server's per-client focus and speaker choice survive),
 * while every other tab/window gets its own. */
export const busClientId = ((): string => {
  try {
    const saved = sessionStorage.getItem(CLIENT_ID_KEY)
    if (saved && saved.startsWith('webclient-')) return saved
  } catch {
    // Storage blocked (sandboxed iframe) — a per-load id still works.
  }
  const id = `webclient-${crypto.randomUUID().slice(0, 8)}`
  try {
    sessionStorage.setItem(CLIENT_ID_KEY, id)
  } catch {
    // Same as above.
  }
  return id
})()

let current: WebSocket | null = null

/** Fire-and-forget client → server message (prompt / interrupt /
 * emit). Returns false while the socket is down — the caller
 * decides the fallback. */
export function busSend(msg: Record<string, unknown>): boolean {
  if (!current || current.readyState !== WebSocket.OPEN) return false
  current.send(JSON.stringify(msg))
  return true
}

export interface EventsConn {
  disconnect: () => void
}

/** Server↔client clock offset (ms), from each `hello_ack`'s
 * `server_time` — turns an event id into a client-side time. */
let clockOffsetMs = 0

/** UTC milliseconds encoded in an event id (`utc_ms × 1000 + n`). */
export function idMs(id: number): number {
  return Math.floor(id / 1000)
}

/** Seconds since the event with this id was emitted, in server time. */
export function idAge(id: number): number {
  return (Date.now() - clockOffsetMs - idMs(id)) / 1000
}

/** Connect to the secretary's /events WebSocket (live events only —
 * nothing is replayed; catching up is REST's job, see
 * docs/reference/event-bus.md). The server sends `hello_ack` (a state snapshot)
 * first; we answer with `hello`. Reconnects with exponential backoff.
 * The same socket carries client → server messages (`busSend`). */
export function connectEvents(
  onEvent: (ev: BusEvent) => void,
  onState?: (connected: boolean) => void,
  /** This tab's pinned conversation (null = coupled), re-announced in
   * every `hello` — the server keeps focus in memory only. */
  focus?: () => string | null
): EventsConn {
  let ws: WebSocket | null = null
  let closed = false
  let retry = 0
  let acked = false
  let timer: ReturnType<typeof setTimeout> | null = null

  function open() {
    const proto = location.protocol === 'https:' ? 'wss' : 'ws'
    ws = new WebSocket(
      `${proto}://${location.host}/agent/events${authQuery()}`
    )
    current = ws
    acked = false
    ws.onopen = () => {
      retry = 0
      ws?.send(
        JSON.stringify({
          type: 'hello',
          client: 'web',
          client_id: busClientId,
          focus: { conversation: focus?.() ?? null },
        })
      )
    }
    ws.onmessage = (m) => {
      const ev = JSON.parse(m.data) as BusEvent
      if (ev.type === 'hello_ack') {
        if (typeof ev.server_time === 'number') {
          clockOffsetMs = Date.now() - ev.server_time
        }
        // The link is usable from here on: the server subscribed our
        // queue before hello_ack went out, so events emitted after
        // this point can't slip the subscribe gap.
        if (!acked) {
          acked = true
          onState?.(true)
        }
      }
      onEvent(ev)
    }
    ws.onclose = (ev) => {
      // 4401 = the AuthGate refused the handshake — surface the login modal.
      if (ev.code === 4401) markAuthRequired()
      if (current === ws) current = null
      onState?.(false)
      if (!closed) {
        timer = setTimeout(open, Math.min(1000 * 2 ** retry++, 10000))
      }
    }
    ws.onerror = () => ws?.close()
  }

  open()
  if (import.meta.env.DEV) {
    // e2e hook: drop the socket as a network blip would.
    ;(window as unknown as { __busDrop?: () => void }).__busDrop = () => ws?.close()
  }
  return {
    disconnect() {
      closed = true
      if (timer) clearTimeout(timer)
      ws?.close()
    },
  }
}
