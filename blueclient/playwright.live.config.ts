import { defineConfig } from '@playwright/test'
import { clientBase, ENV } from './e2e-live/stack'

// The stack under test is a live, already-running env — launched by
// `bdirector -<env>` / run_blue_director.sh, probed via Port Keeper by
// e2e-live/stack.ts (read-only `get`). No webServer, no globalSetup:
// nothing here may mutate the env. `scripts/e2e/e2e-live.sh <env>` is the
// entry point; it pre-flights the client/director ports so a stopped
// env fails with a clear error instead of blind test failures.
export default defineConfig({
  testDir: './e2e-live/specs',
  // A real backend streams real answers — generous ceiling.
  timeout: 60_000,
  retries: 0,
  // The env's live conversation is shared — serial, always.
  workers: 1,
  reporter: 'list',
  use: {
    baseURL: clientBase,
    trace: 'retain-on-failure',
  },
  metadata: { env: ENV },
})
