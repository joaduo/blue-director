import { beforeEach, describe, expect, it, vi } from 'vitest'
import { storage, storageKeys } from './storage'

/** In-memory localStorage stub — the node test env has none. */
function installLocalStorage() {
  const map = new Map<string, string>()
  const stub = {
    getItem: vi.fn((k: string) => map.get(k) ?? null),
    setItem: vi.fn((k: string, v: string) => void map.set(k, v)),
    removeItem: vi.fn((k: string) => void map.delete(k)),
    clear: () => map.clear(),
  }
  vi.stubGlobal('localStorage', stub)
  return stub
}

describe('storage', () => {
  beforeEach(() => {
    installLocalStorage()
  })

  it('round-trips string values', () => {
    storage.set('k', 'v')
    expect(storage.get('k')).toBe('v')
    storage.remove('k')
    expect(storage.get('k')).toBeNull()
  })

  it('round-trips JSON values', () => {
    storage.setJson('j', { a: 1, b: 'x' })
    expect(storage.getJson('j')).toEqual({ a: 1, b: 'x' })
  })

  it('returns null for absent and corrupt JSON', () => {
    expect(storage.getJson('missing')).toBeNull()
    storage.set('bad', '{not json')
    expect(storage.getJson('bad')).toBeNull()
  })

  it('falls back instead of throwing on blocked storage', () => {
    vi.stubGlobal('localStorage', {
      getItem: () => {
        throw new Error('blocked')
      },
      setItem: () => {
        throw new Error('blocked')
      },
      removeItem: () => {
        throw new Error('blocked')
      },
    })
    expect(storage.get('k')).toBeNull()
    expect(storage.getJson('k')).toBeNull()
    expect(() => storage.set('k', 'v')).not.toThrow()
    expect(() => storage.setJson('k', {})).not.toThrow()
    expect(() => storage.remove('k')).not.toThrow()
  })
})

describe('storageKeys', () => {
  it('names every persisted key with the blueclient prefix', () => {
    expect(storageKeys.settings).toBe('blueclient.settings')
    expect(storageKeys.auth).toBe('blueclient.auth')
    expect(storageKeys.drafts).toBe('blueclient.drafts')
    expect(storageKeys.handsFreePause).toBe('blueclient.handsfree.paused')
  })

  it('derives the merge-dismiss key per session', () => {
    expect(storageKeys.mergeDismissed('b-123')).toBe(
      'blue-merge-card-dismissed-b-123'
    )
  })
})
