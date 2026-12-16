import { ref } from 'vue'
import { storage, storageKeys } from './storage'

/** Client credentials for the secretary/voice `AuthGate`, persisted
 * in localStorage. Only the client holds the real password: what is
 * stored and sent is H1, the client-side hash
 * `sha256("blue-secretary:1:" + user + ":" + password)` — the same
 * contract `port_keeper.clients` documents. REST calls carry it as
 * `Authorization: Basic user:H1`; the /events WebSocket carries it as
 * `?user=&password=H1` (browsers can't set WS headers — the gate
 * accepts the query form for exactly this case). Servers forward H1
 * to PortKeeper's /clients/verify; a locally configured `auth:` pair
 * still takes the raw password instead (it shadows keeper auth). */
const KEY = storageKeys.auth
const CONTEXT = 'blue-secretary:1'

function load(): { user: string | null; h1: string | null } {
  const s = storage.getJson<{ user?: string; h1?: string }>(KEY) ?? {}
  return { user: s.user || null, h1: s.h1 || null }
}

const saved = load()
export const authUser = ref<string | null>(saved.user)
const credential = ref<string | null>(saved.h1)

/** Set when a request is rejected (HTTP 401 / WS close 4401) — the
 * servers demand credentials and drives the login modal. */
export const authRequired = ref(false)

export function markAuthRequired() {
  authRequired.value = true
}

async function h1(user: string, password: string): Promise<string> {
  const data = new TextEncoder().encode(`${CONTEXT}:${user}:${password}`)
  const buf = await crypto.subtle.digest('SHA-256', data)
  return [...new Uint8Array(buf)]
    .map((b) => b.toString(16).padStart(2, '0'))
    .join('')
}

/** Persist the user + the derived H1 (never the plaintext password). */
export async function saveCredentials(
  user: string,
  password: string
): Promise<void> {
  authUser.value = user || null
  credential.value = authUser.value
    ? await h1(authUser.value, password)
    : null
  if (authUser.value) {
    storage.setJson(KEY, { user: authUser.value, h1: credential.value })
  } else {
    storage.remove(KEY)
  }
}

export function authHeaders(): Record<string, string> {
  if (!authUser.value || !credential.value) return {}
  try {
    return {
      Authorization: `Basic ${btoa(`${authUser.value}:${credential.value}`)}`,
    }
  } catch {
    return {} // non-latin1 chars can't go in a Basic header
  }
}

/** Query-string credentials for the WS handshake URL ('' when unset). */
export function authQuery(): string {
  if (!authUser.value || !credential.value) return ''
  const p = new URLSearchParams()
  p.set('user', authUser.value)
  p.set('password', credential.value)
  return `?${p}`
}
