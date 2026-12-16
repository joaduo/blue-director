import { rmSync } from 'node:fs'
import { E2E_HOME } from './stack'

export default function globalTeardown() {
  rmSync(E2E_HOME, { recursive: true, force: true })
}
