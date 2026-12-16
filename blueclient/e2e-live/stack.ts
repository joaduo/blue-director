/** Live-env target resolution — the system under test is an env that
 * is already running (bdirector / run_blue_director.sh), so ports are
 * READ with `pkeeper get`, never registered. `E2E_ENV` picks the env
 * (default dev); `E2E_AUTH_FILE` relocates the e2e client credential. */
import { execSync } from 'node:child_process'
import { homedir } from 'node:os'
import { join } from 'node:path'

const GROUP = 'blue-secretary'

export const ENV = process.env.E2E_ENV || 'dev'

/** `{"user","h1","password"}` — see docs/operations/dev-as-secretary.md. `h1` is
 * the on-wire credential; `password` is only consumed by the
 * login-modal spec (kept optional on purpose). */
export const AUTH_FILE =
  process.env.E2E_AUTH_FILE ||
  join(homedir(), '.config', 'blue-secretary', 'e2e-auth.json')

function pkeeper(args: string): string {
  const PATH = `${process.env.PATH ?? ''}:${homedir()}/.local/bin`
  return execSync(`pkeeper ${args}`, {
    encoding: 'utf8',
    env: { ...process.env, PATH },
    stdio: ['ignore', 'pipe', 'pipe'],
  }).trim()
}

/** Registered port for a role, or null when the keeper can't name it. */
function lookup(role: string): number | null {
  try {
    const port = Number(pkeeper(`get ${GROUP}/${ENV}/${role} -f port`))
    return Number.isInteger(port) && port > 0 ? port : null
  } catch {
    return null
  }
}

/** Read-only port lookup — fails loudly so the suite reports a wrong
 * env instead of running blind. `alts` covers renamed roles (the
 * director used to register as 'blue-secretary'). */
function port(role: string, ...alts: string[]): number {
  for (const r of [role, ...alts]) {
    const p = lookup(r)
    if (p) return p
  }
  throw new Error(
    `no Port Keeper record for ${GROUP}/${ENV}/${role} — is the ` +
      `'${ENV}' env known to the keeper? (pkeeper list; the suite ` +
      `never registers, launch the env first or set E2E_ENV)`
  )
}

export const clientPort = port('blue-web-client')
export const agentPort = port('blue-director', 'blue-secretary')

export const clientBase = `http://127.0.0.1:${clientPort}`
export const agentBase = `http://127.0.0.1:${agentPort}`
export const agentWs = `ws://127.0.0.1:${agentPort}`
