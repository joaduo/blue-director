import { defineConfig } from 'vitest/config'
import vue from '@vitejs/plugin-vue'

// Unit tests live next to the sources they cover (`src/**.test.ts`)
// and target pure modules — the e2e suite (e2e/, Playwright) owns
// stack-level behavior. Node environment: anything needing browser
// APIs stubs them per-test.
export default defineConfig({
  plugins: [vue()],
  test: {
    environment: 'node',
    include: ['src/**/*.test.ts'],
  },
})
