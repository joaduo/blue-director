/** Typed localStorage access for the app. Every persisted key lives
 * in `storageKeys` so the storage layout is a one-file read; the
 * `storage` accessors can't crash on blocked storage (sandboxed
 * iframe, private mode, quota) — reads fall back to null, failed
 * writes are swallowed and the in-memory state stands. */

export const storageKeys = {
  settings: 'blueclient.settings',
  auth: 'blueclient.auth',
  drafts: 'blueclient.drafts',
  draftCarets: 'blueclient.draftCarets',
  handsFreePause: 'blueclient.handsfree.paused',
  mergeDismissed: (blueId: string) => `blue-merge-card-dismissed-${blueId}`,
} as const

export const storage = {
  get(key: string): string | null {
    try {
      return localStorage.getItem(key)
    } catch {
      return null
    }
  },
  set(key: string, value: string): void {
    try {
      localStorage.setItem(key, value)
    } catch {
      // Quota / private mode — the in-memory state still stands.
    }
  },
  remove(key: string): void {
    try {
      localStorage.removeItem(key)
    } catch {
      // ignore
    }
  },
  /** Parsed JSON value, or null when absent/corrupt/blocked. */
  getJson<T>(key: string): T | null {
    const raw = storage.get(key)
    if (!raw) return null
    try {
      return JSON.parse(raw) as T
    } catch {
      return null
    }
  },
  setJson(key: string, value: unknown): void {
    storage.set(key, JSON.stringify(value))
  },
}
