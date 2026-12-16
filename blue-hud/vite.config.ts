import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import tailwindcss from '@tailwindcss/vite'

// Same proxy contract as blueclient: /agent -> director, /voice ->
// voice server; envs override per screen window. The listen port is
// never baked in — run_blue_director.sh resolves the env's blue-hud
// Port Keeper record and passes --port/--strictPort (bare `pnpm dev`
// falls back to vite's default).
declare const process: { env: Record<string, string | undefined> }

const voicePort = process.env.BLUEBUTTON_VOICE_PORT ?? '8765'
const agentPort = process.env.BLUEBUTTON_AGENT_PORT ?? '8766'

const allowedHosts = (process.env.BLUE_WEB_CLIENT_ALLOW_HOST ?? '')
  .split(',')
  .map((h) => h.trim())
  .filter(Boolean)

const proxy = {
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
    host: '127.0.0.1',
    allowedHosts,
    proxy,
  },
  preview: {
    host: '127.0.0.1',
    allowedHosts,
    proxy,
  },
})
