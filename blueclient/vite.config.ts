import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import tailwindcss from '@tailwindcss/vite'

// Config runs in Node but the project ships without @types/node.
declare const process: { env: Record<string, string | undefined> }
declare const Buffer: {
  from(s: string): { toString(enc: string): string }
}

// Per-environment proxy targets (run_blue_director.sh / bbutton export
// these per screen window); defaults match config.yaml / agent_config.yaml.
const voicePort = process.env.BLUEBUTTON_VOICE_PORT ?? '8765'
const agentPort = process.env.BLUEBUTTON_AGENT_PORT ?? '8766'

// Remote access comes through a reverse proxy on this machine
// (Tailscale Serve), so the dev server listens on loopback only and
// the proxy's public name(s) must pass vite's Host check:
// BLUE_WEB_CLIENT_ALLOW_HOST is a comma-separated list of hosts
// (".example.net" also matches subdomains).
// BLUE_WEB_CLIENT_BIND widens the bind address — the docker-single
// testbed sets 0.0.0.0 so the host-published port reaches the
// container's interface.
const bindHost = process.env.BLUE_WEB_CLIENT_BIND ?? '127.0.0.1'
const allowedHosts = (process.env.BLUE_WEB_CLIENT_ALLOW_HOST ?? '')
  .split(',')
  .map((h) => h.trim())
  .filter(Boolean)

// `vite preview` ignores server.* — one shared listener block so the
// dev server and the prod-mode preview cannot drift apart.
const proxy = {
  // Client credentials travel in the browser's own Authorization
  // header / WS query — the proxy forwards them untouched.
  '/agent': {
    target: `http://127.0.0.1:${agentPort}`,
    changeOrigin: true,
    ws: true,
    rewrite: (p: string) => p.replace(/^\/agent/, ''),
  },
  '/voice': {
    target: `http://127.0.0.1:${voicePort}`,
    changeOrigin: true,
    ws: true,
    rewrite: (p: string) => p.replace(/^\/voice/, ''),
  },
}

export default defineConfig({
  envPrefix: ['VITE_', 'BLUEBUTTON_'],
  plugins: [vue(), tailwindcss()],
  server: {
    host: bindHost,
    allowedHosts,
    port: 5177,
    proxy,
  },
  preview: {
    host: bindHost,
    allowedHosts,
    port: 5177,
    proxy,
  },
})
