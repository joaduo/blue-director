import { AGENT, del, get, put } from './http'

/** One writable secret's status — `set` stays null when the keeper
 * couldn't answer for that target (offline, no grant). Values never
 * leave the director's response — this surface is write/status only. */
export interface SecretStatus {
  name: string
  target: string
  set: boolean | null
}

export const secretsList = () =>
  get<{ secrets: SecretStatus[] }>(AGENT, '/secrets')

/** Create or update — `mode` pins the verb server-side ('create'
 * 409s on an existing secret, 'update' 404s on a missing one). */
export const secretSet = (
  name: string,
  value: string,
  mode?: 'create' | 'update'
) =>
  put<{ name: string; target: string; verb: string }>(
    AGENT,
    `/secrets/${encodeURIComponent(name)}`,
    mode ? { value, mode } : { value }
  )

export const secretDelete = (name: string) =>
  del<{ name: string; target: string; verb: string }>(
    AGENT,
    `/secrets/${encodeURIComponent(name)}`
  )
