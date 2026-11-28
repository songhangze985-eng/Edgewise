import assert from 'node:assert/strict'
import test from 'node:test'
import { readPersistedAuth, readPersistedToken } from '../src/stores/persistedAuth.js'

test('persisted credentials survive legacy envelopes and unavailable storage', () => {
  const original = Object.getOwnPropertyDescriptor(globalThis, 'localStorage')
  let raw
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: {
    getItem(key) {
      assert.equal(key, 'edgewise-auth')
      if (raw instanceof Error) throw raw
      return raw
    },
  } })
  try {
    for (raw of [null, '{', 'null', '{}', new Error('storage disabled')]) {
      assert.equal(readPersistedToken(), null)
    }
    const state = { user: { id: 'account' }, accessToken: 'session', isAuthenticated: true }
    raw = JSON.stringify({ state, version: 0 })
    assert.deepEqual(readPersistedAuth(), state)
    assert.equal(readPersistedToken(), 'session')
  } finally {
    if (original) Object.defineProperty(globalThis, 'localStorage', original)
    else delete globalThis.localStorage
  }
})
