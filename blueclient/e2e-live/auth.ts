/** The live env's e2e client credential, minted once per env user:
 *
 *   echo "$PASS" | port-keeper client hash e2e \
 *     | port-keeper client set <env>/e2e 'blue-secretary/<env>/*'
 *
 * then written to ~/.config/blue-secretary/e2e-auth.json as
 * `{"user","h1","password"}` — h1 is what the suite stores in the
 * browser (the real returning-session contract), `password` only
 * exists so the login-modal spec can type it. See
 * docs/operations/dev-as-secretary.md. */
import { readFileSync } from 'node:fs'
import { AUTH_FILE, ENV } from './stack'

export interface E2eAuth {
  user: string
  /** On-wire credential (sha256 of "blue-secretary:1:user:password"). */
  h1?: string
  /** Plaintext — optional; only the login-modal spec consumes it. */
  password?: string
}

export function loadAuth(): E2eAuth | null {
  try {
    const raw = JSON.parse(readFileSync(AUTH_FILE, 'utf8')) as E2eAuth
    return raw && typeof raw.user === 'string' && raw.user ? raw : null
  } catch {
    return null
  }
}

/** Skip reason when the suite can't authenticate, else null. */
export function authProblem(auth: E2eAuth | null): string | null {
  if (!auth) {
    return (
      `no readable e2e auth file at ${AUTH_FILE} — mint the '${ENV}' ` +
      `env's e2e client (port-keeper client hash|set ${ENV}/e2e …) and ` +
      `write {"user","h1"} there; see docs/operations/dev-as-secretary.md`
    )
  }
  if (!auth.h1) {
    return `${AUTH_FILE} has no "h1" — store the client's on-wire credential there`
  }
  return null
}
