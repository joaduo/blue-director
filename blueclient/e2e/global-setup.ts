import { mkdirSync } from 'node:fs'
import { E2E_HOME } from './stack'

/** Make sure the throwaway secretary home exists. The wipe that makes
 * each run start fresh lives in e2e/agent.sh: Playwright starts the
 * webServer before globalSetup, so wiping here would pull the boot
 * conversation out from under the running server. */
export default function globalSetup() {
  mkdirSync(E2E_HOME, { recursive: true })
}
