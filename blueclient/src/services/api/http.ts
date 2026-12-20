import { authHeaders, markAuthRequired } from '../auth'

export const AGENT = '/agent'
export const VOICE = '/voice'

/** Non-2xx response. `message` keeps the historic `status: body`
 * shape; `detail` is the parsed FastAPI `detail` when the body is JSON. */
export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
    readonly detail: unknown
  ) {
    super(message)
    this.name = 'ApiError'
  }
}

export async function j<T>(res: Response): Promise<T> {
  if (res.status === 401) markAuthRequired()
  if (!res.ok) {
    const text = await res.text()
    let detail: unknown = null
    try {
      detail = (JSON.parse(text) as { detail?: unknown })?.detail ?? null
    } catch {
      // Non-JSON body — the message carries it.
    }
    throw new ApiError(`${res.status}: ${text.slice(0, 200)}`, res.status, detail)
  }
  return res.json() as Promise<T>
}

/** Human message for a failed call: a structured `detail`'s
 * `message` (e.g. invalid_model, session_busy), else the error text. */
export function apiErrorText(e: unknown): string {
  if (e instanceof ApiError) {
    const d = e.detail
    if (typeof d === 'string') return d
    if (d && typeof d === 'object') {
      const o = d as { message?: unknown; error?: unknown }
      if (typeof o.message === 'string' && o.message) return o.message
      if (typeof o.error === 'string' && o.error) return o.error
    }
  }
  return e instanceof Error ? e.message : String(e)
}

/** A plan name is a nested path (`dir/sub/plan.md`): encode each
 * segment, never the '/' separators. */
export const planPath = (name: string) =>
  name.split('/').map(encodeURIComponent).join('/')

export const get = <T>(base: string, path: string) =>
  fetch(base + path, { headers: authHeaders() }).then((r) => j<T>(r))

export const post = <T>(base: string, path: string, body?: unknown) =>
  fetch(base + path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...authHeaders() },
    body: JSON.stringify(body ?? {}),
  }).then((r) => j<T>(r))

export const put = <T>(base: string, path: string, body?: unknown) =>
  fetch(base + path, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json', ...authHeaders() },
    body: JSON.stringify(body ?? {}),
  }).then((r) => j<T>(r))

export const patch = <T>(base: string, path: string, body?: unknown) =>
  fetch(base + path, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json', ...authHeaders() },
    body: JSON.stringify(body ?? {}),
  }).then((r) => j<T>(r))

/** GET a server-sent-event stream with the auth headers `EventSource`
 * can't send — calls `onEvent` per `event:`/`data:` block and
 * resolves when the server closes the stream. Abort via `signal`. */
export async function sse(
  base: string,
  path: string,
  onEvent: (event: string, data: unknown) => void,
  signal?: AbortSignal
): Promise<void> {
  const res = await fetch(base + path, {
    headers: { Accept: 'text/event-stream', ...authHeaders() },
    signal,
  })
  if (res.status === 401) markAuthRequired()
  if (!res.ok || !res.body) {
    throw new Error(`${res.status}: ${(await res.text()).slice(0, 200)}`)
  }
  const reader = res.body.pipeThrough(new TextDecoderStream()).getReader()
  let buf = ''
  const flush = (block: string) => {
    let event = 'message'
    const data: string[] = []
    for (const line of block.split('\n')) {
      if (line.startsWith('event:')) event = line.slice(6).trim()
      else if (line.startsWith('data:')) data.push(line.slice(5).trimStart())
    }
    if (data.length) onEvent(event, JSON.parse(data.join('\n')))
  }
  for (;;) {
    const { value, done } = await reader.read()
    if (done) break
    buf += value.replace(/\r\n/g, '\n')
    let i: number
    while ((i = buf.indexOf('\n\n')) >= 0) {
      flush(buf.slice(0, i))
      buf = buf.slice(i + 2)
    }
  }
  if (buf.trim()) flush(buf)
}

export const del = <T>(base: string, path: string) =>
  fetch(base + path, { method: 'DELETE', headers: authHeaders() }).then(
    (r) => j<T>(r)
  )
