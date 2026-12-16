import { defineConfig } from '@playwright/test'
import {
  agentBase,
  agentPort,
  clientBase,
  clientPort,
  E2E_HOME,
  secagentPort,
  voicePort,
} from './e2e/stack'

// The stack: secagent sidecar (blue-agent serve + the deterministic
// echo ACP agent) + real agent server + real vite dev server, on
// Port Keeper test ports — never collides with the dev/beta screen
// sessions. No voice server.
export default defineConfig({
  testDir: './e2e/specs',
  timeout: 30_000,
  retries: 0,
  // One conversation shared per run — serial until tests learn to
  // create their own conversations.
  workers: 1,
  reporter: 'list',
  globalSetup: './e2e/global-setup.ts',
  globalTeardown: './e2e/global-teardown.ts',
  use: {
    baseURL: clientBase,
    trace: 'retain-on-failure',
  },
  webServer: [
    {
      command: './e2e/agent.sh',
      env: {
        E2E_HOME,
        E2E_AGENT_PORT: String(agentPort),
        E2E_SECAGENT_PORT: String(secagentPort),
      },
      url: `${agentBase}/health`,
      timeout: 60_000,
    },
    {
      command: `npm run dev -- --port ${clientPort} --strictPort`,
      env: {
        BLUEBUTTON_AGENT_PORT: String(agentPort),
        BLUEBUTTON_VOICE_PORT: String(voicePort),
        BLUEBUTTON_ENV: 'test',
      },
      url: clientBase,
      timeout: 60_000,
    },
  ],
})
