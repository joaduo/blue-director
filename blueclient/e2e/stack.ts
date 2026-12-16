/** Shared E2E stack constants — ports come from Port Keeper so the
 * test env never collides with the dev/beta stacks. `register` is
 * idempotent: the same group/env/role triple always maps to the same
 * port, in the Playwright config process and in every worker. */
import { execSync } from 'node:child_process'
import { homedir, tmpdir } from 'node:os'
import { join } from 'node:path'

const GROUP = 'blue-secretary'
/** `E2E_ENV` points the suite at another keeper env (e.g. an
 * ephemeral `pkeeper env create blue-secretary` one) when the test
 * env's ports are taken by a foreign process. */
const ENV = process.env.E2E_ENV ?? 'test'

/** Throwaway secretary home — recreated per run by globalSetup; the
 * agent server also runs with HOME pointed here so user-level
 * ~/.config/blue-secretary never leaks in. */
export const E2E_HOME = join(tmpdir(), 'blueclient-e2e-home')

function pkeeper(args: string): string {
  const PATH = `${process.env.PATH ?? ''}:${homedir()}/.local/bin`
  try {
    return execSync(`pkeeper ${args}`, {
      encoding: 'utf8',
      env: { ...process.env, PATH },
    }).trim()
  } catch (e) {
    throw new Error(
      `pkeeper ${args} failed — is port-keeper installed? ` +
        `(scripts/install links ~/.local/bin/pkeeper). ${e}`
    )
  }
}

/** Idempotent claim — first call allocates, later calls return the
 * same port. */
function register(role: string): number {
  return Number(pkeeper(`register ${GROUP}/${ENV}/${role} -f port`))
}

export const agentPort = register('blue-director')
/** Agent sidecar (`blue-agent serve`) — the echo ACP agent runs here;
 * agent.sh spawns it next to the secretary. */
export const secagentPort = register('secagent')
export const clientPort = register('blue-web-client')
/** Registered but unused — keeps the label/proxy pointing at a real
 * record and stops anything else from claiming it. */
export const voicePort = register('voice-server')

export const agentBase = `http://127.0.0.1:${agentPort}`
export const secagentBase = `http://127.0.0.1:${secagentPort}`
export const clientBase = `http://127.0.0.1:${clientPort}`
export const agentWs = `ws://127.0.0.1:${agentPort}`
